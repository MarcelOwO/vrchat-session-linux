//! I/O on an eye service channel owned by the session.
use sranipal_core::wire::{
    self,
    broker::{self, Broker, Pending},
    Message, Mode,
};
use sranipal_usb::{sys::Kernel, Device, Error as UsbError};

/// All deadlines are absolute CLOCK_MONOTONIC seconds.
pub trait SessionTransport {
    fn write_bulk(&mut self, bytes: &[u8], deadline: f64) -> sranipal_usb::Result<usize>;
    fn read_bulk(&mut self, deadline: f64) -> sranipal_usb::Result<Option<Vec<u8>>>;
    /// Observe data already queued at the instant a request expires. An
    /// implementation without a separate queue may do its ordinary zero-wait read.
    fn try_read_bulk(&mut self, now: f64) -> sranipal_usb::Result<Option<Vec<u8>>> {
        self.read_bulk(now)
    }
    fn close_channel(&mut self, channel: u32, deadline: f64) -> sranipal_usb::Result<()>;
    fn close(&mut self);
}

impl<K: Kernel> SessionTransport for Device<K> {
    fn write_bulk(&mut self, bytes: &[u8], deadline: f64) -> sranipal_usb::Result<usize> {
        self.write(bytes, deadline)
    }
    fn read_bulk(&mut self, deadline: f64) -> sranipal_usb::Result<Option<Vec<u8>>> {
        self.read(deadline, None)
    }
    fn try_read_bulk(&mut self, _: f64) -> sranipal_usb::Result<Option<Vec<u8>>> {
        self.try_read_queued()
    }
    fn close_channel(&mut self, channel: u32, deadline: f64) -> sranipal_usb::Result<()> {
        self.channel(channel, false, deadline)
    }
    fn close(&mut self) {
        Device::close(self);
    }
}

#[derive(Debug)]
pub enum RequestError {
    Broker(broker::Error),
    Framing(wire::Error),
    Usb(UsbError),
    ShortWrite { expected: usize, written: usize },
}

pub(crate) struct RequestTiming {
    pub now: f64,
    pub timeout: f64,
    pub deadline: f64,
}

/// Allocate one request identity before its first write. A short or uncertain
/// write stays associated with that identity until the session retires it.
pub(crate) fn send_request(
    source: &mut impl SessionTransport,
    broker: &mut Broker,
    mode: Mode,
    opcode: u32,
    payload: Vec<u8>,
    timing: RequestTiming,
) -> Result<Pending, RequestError> {
    let id = broker.next_identity().map_err(RequestError::Broker)?;
    let inner = Message {
        words: [0x51, id, 0, opcode, 0],
        payload,
    }
    .encode()
    .map_err(RequestError::Framing)?;
    let chunks =
        match mode {
            Mode::Service => vec![inner],
            Mode::Platform(channel) => {
                wire::platform_writes(&inner, channel).map_err(RequestError::Framing)?
            }
            mode => vec![wire::wrap(&inner, 0, mode == Mode::ExcludesPrefix)
                .map_err(RequestError::Framing)?],
        };
    let pending = broker
        .commit(id, opcode, timing.now, timing.timeout)
        .map_err(RequestError::Broker)?;
    for bytes in chunks {
        let written = source
            .write_bulk(&bytes, pending.deadline.min(timing.deadline))
            .map_err(RequestError::Usb)?;
        if written != bytes.len() {
            return Err(RequestError::ShortWrite {
                expected: bytes.len(),
                written,
            });
        }
    }
    Ok(pending)
}
