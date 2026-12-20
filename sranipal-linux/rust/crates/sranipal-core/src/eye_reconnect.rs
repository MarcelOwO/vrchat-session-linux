//! Reconnect supervision for an already configured eye service. The caller
//! supplies verified streaming identity and reports recoverable disconnects.
pub const MAX_PORT: usize = 255; // Linux sysfs basename
pub const MAX_UNIT: usize = 4096;
pub const MAX_HID_SERIAL: usize = 255; // HIDIOCGRAWUNIQ(256), excluding terminator

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Identity {
    pub usb_port: String,
    pub unit_serial: String,
    pub hid_port: Option<String>,
    pub hid_serial: Option<Vec<u8>>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Error {
    InvalidPolicy,
    InvalidIdentity,
    AlreadyBound,
    ExplicitIdentity,
    CounterExhausted,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Start {
    Run,
    Stop(i32),
    Expired,
}

pub struct Supervisor {
    learn: bool,
    limit: u64,
    interval: f64,
    attempts: u64,
    identity: Option<Identity>,
}

impl Supervisor {
    pub fn new(learn: bool, limit: u64, interval: f64) -> Result<Self, Error> {
        if !interval.is_finite() || interval <= 0. {
            return Err(Error::InvalidPolicy);
        }
        Ok(Self {
            learn,
            limit,
            interval,
            attempts: 0,
            identity: None,
        })
    }

    pub fn identity(&self) -> Option<&Identity> {
        self.identity.as_ref()
    }

    pub fn attempts(&self) -> u64 {
        self.attempts
    }

    /// Called once when a session first reaches streaming. A failed bind never
    /// replaces an identity or makes an initial disconnect eligible for retry.
    pub fn bind_streaming(&mut self, identity: Identity) -> Result<(), Error> {
        if !self.learn {
            return Err(Error::ExplicitIdentity);
        }
        if self.identity.is_some() {
            return Err(Error::AlreadyBound);
        }
        let valid_port =
            |port: &str| !port.is_empty() && port.len() <= MAX_PORT && !port.contains('\0');
        if !valid_port(&identity.usb_port)
            || identity.unit_serial.is_empty()
            || identity.unit_serial.len() > MAX_UNIT
            || !identity.unit_serial.is_ascii()
            || identity.unit_serial.contains('\0')
            || identity
                .hid_port
                .as_deref()
                .is_some_and(|port| !valid_port(port))
            || identity
                .hid_serial
                .as_ref()
                .is_some_and(|serial| serial.len() > MAX_HID_SERIAL)
        {
            return Err(Error::InvalidIdentity);
        }
        self.identity = Some(identity);
        Ok(())
    }

    /// Return the delay only for a retryable disconnect. The caller retains
    /// its original error when the deadline, startup rule or limit ends recovery.
    pub fn retry(&mut self, remaining: Option<f64>) -> Result<Option<f64>, Error> {
        if remaining.is_some_and(f64::is_nan) {
            return Err(Error::InvalidPolicy);
        }
        if (self.learn && self.identity.is_none())
            || (self.limit > 0 && self.attempts >= self.limit)
            || remaining.is_some_and(|s| s <= 0.)
        {
            return Ok(None);
        }
        let delay = remaining.map_or(self.interval, |time| time.min(self.interval));
        self.attempts = self
            .attempts
            .checked_add(1)
            .ok_or(Error::CounterExhausted)?;
        Ok(Some(delay))
    }

    pub fn start(
        stopped: bool,
        require_fresh: bool,
        remaining: Option<f64>,
    ) -> Result<Start, Error> {
        if stopped {
            return Ok(Start::Stop(if require_fresh { 2 } else { 0 }));
        }
        if remaining.is_some_and(f64::is_nan) {
            return Err(Error::InvalidPolicy);
        }
        Ok(if remaining.is_some_and(|s| s <= 0.) {
            Start::Expired
        } else {
            Start::Run
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn identity() -> Identity {
        Identity {
            usb_port: "1-2.3".into(),
            unit_serial: "unit A".into(),
            hid_port: Some("1-2.1".into()),
            hid_serial: Some(vec![0, 0xff, b'Q']),
        }
    }

    #[test]
    fn learns_once_then_preserves_identity_and_remaining_budget() {
        let mut s = Supervisor::new(true, 2, 2.).unwrap();
        assert_eq!(s.retry(None), Ok(None));
        let id = identity();
        let mut bad = id.clone();
        bad.unit_serial.push('\0');
        assert_eq!(s.bind_streaming(bad), Err(Error::InvalidIdentity));
        assert_eq!(s.retry(None), Ok(None));
        s.bind_streaming(id.clone()).unwrap();
        let mut replacement = id.clone();
        replacement.usb_port = "3-4".into();
        assert_eq!(s.bind_streaming(replacement), Err(Error::AlreadyBound));
        assert_eq!(s.retry(Some(10.)), Ok(Some(2.)));
        assert_eq!(s.retry(Some(0.)), Ok(None));
        assert_eq!(s.retry(Some(0.125)), Ok(Some(0.125)));
        assert_eq!(s.retry(None), Ok(None));
        assert_eq!(s.attempts(), 2);
        assert_eq!(s.identity(), Some(&id));
    }

    #[test]
    fn explicit_retries_initial_disconnect_and_preserves_stop_status() {
        let mut s = Supervisor::new(false, 0, 0.1).unwrap();
        assert_eq!(s.bind_streaming(identity()), Err(Error::ExplicitIdentity));
        for _ in 0..1000 {
            assert_eq!(s.retry(None), Ok(Some(0.1)));
        }
        assert_eq!(s.retry(Some(-0.)), Ok(None));
        assert_eq!(s.retry(Some(f64::NAN)), Err(Error::InvalidPolicy));
        assert_eq!(s.attempts(), 1000);
        assert_eq!(Supervisor::start(true, true, Some(0.)), Ok(Start::Stop(2)));
        assert_eq!(Supervisor::start(true, false, None), Ok(Start::Stop(0)));
        assert_eq!(Supervisor::start(false, true, Some(0.)), Ok(Start::Expired));
        assert_eq!(
            Supervisor::start(false, false, Some(f64::INFINITY)),
            Ok(Start::Run)
        );
    }

    #[test]
    fn unit_serial_boundaries_optional_hid_and_invalid_policy() {
        let mut s = Supervisor::new(true, 0, 1.).unwrap();
        let mut id = identity();
        id.hid_serial = None;
        id.hid_port = None;
        for serial in ["".to_owned(), "λ".to_owned(), "x".repeat(MAX_UNIT + 1)] {
            id.unit_serial = serial;
            assert_eq!(s.bind_streaming(id.clone()), Err(Error::InvalidIdentity));
        }
        id.unit_serial = "x".repeat(MAX_UNIT);
        s.bind_streaming(id.clone()).unwrap();
        assert_eq!(s.identity(), Some(&id));
        for interval in [0., -1., f64::NAN, f64::INFINITY] {
            assert!(Supervisor::new(true, 0, interval).is_err());
        }
    }
}
