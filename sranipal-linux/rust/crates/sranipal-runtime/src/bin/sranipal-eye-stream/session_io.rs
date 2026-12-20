//! Simulated session writes and replies shared by startup and shutdown traces.
use super::{write_report, Port, StreamTransport};
use serde::Deserialize;
use serde_json::{json, Value};
use sranipal_runtime::{eye_link::SessionTransport, Result};
use sranipal_usb::{Error as UsbError, Kind};
use std::fmt::Write as _;

#[derive(Deserialize)]
#[serde(rename_all = "lowercase")]
pub(super) enum WriteError {
    Short,
    Disconnected,
}

#[derive(Default)]
pub(super) struct Exchange {
    writes: Vec<String>,
    pub(super) write_error: Option<WriteError>,
    pub(super) channel_close_error: bool,
    channel_closed: bool,
    transport_closed: bool,
}

impl SessionTransport for Port<'_> {
    fn write_bulk(&mut self, bytes: &[u8], _: f64) -> sranipal_usb::Result<usize> {
        let mut hex = String::with_capacity(bytes.len() * 2);
        for byte in bytes {
            write!(hex, "{byte:02x}").expect("writing to a String");
        }
        let mut trace = self.trace.borrow_mut();
        trace.exchange.writes.push(hex);
        match trace.exchange.write_error.take() {
            Some(WriteError::Short) => Ok(bytes.len().saturating_sub(1)),
            Some(WriteError::Disconnected) => Err(UsbError {
                kind: Kind::Disconnected,
                errno: libc::ENODEV,
            }),
            None => Ok(bytes.len()),
        }
    }

    fn read_bulk(&mut self, deadline: f64) -> sranipal_usb::Result<Option<Vec<u8>>> {
        StreamTransport::read_bulk(self, deadline)
    }

    fn close_channel(&mut self, _: u32, _: f64) -> sranipal_usb::Result<()> {
        let mut trace = self.trace.borrow_mut();
        if trace.exchange.channel_close_error {
            return Err(UsbError {
                kind: Kind::Io,
                errno: libc::EIO,
            });
        }
        trace.exchange.channel_closed = true;
        Ok(())
    }

    fn close(&mut self) {
        self.trace.borrow_mut().exchange.transport_closed = true;
    }
}

impl Exchange {
    pub(super) fn report(&mut self, mut row: Value) -> Result<()> {
        row["writes"] = json!(std::mem::take(&mut self.writes));
        row["transport_closed"] = json!(self.transport_closed);
        row["channel_closed"] = json!(self.channel_closed);
        write_report(&row)
    }
}

impl Drop for Port<'_> {
    fn drop(&mut self) {
        self.close();
    }
}
