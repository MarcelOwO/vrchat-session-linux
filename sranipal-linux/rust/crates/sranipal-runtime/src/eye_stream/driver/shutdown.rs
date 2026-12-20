use super::{seconds, ClockRequests, DriverError, EyeDriver, EyeStream, State};
use crate::{
    eye_shutdown::{compatible_modes, EyeShutdown, ShutdownError, ShutdownTransport},
    Error, Result,
};
use sranipal_core::wire::{broker::Broker, Mode};

/// The host checks these under its control-queue lock. It must stop accepting
/// new operations before handing the established broker and transport over.
/// A preflight rejection leaves the session streaming and the queues reusable.
#[derive(Clone, Copy, Debug, Default)]
pub struct ShutdownGuard {
    pub device_control_busy: bool,
    pub calibration_busy: bool,
    pub calibration_active: bool,
}

#[derive(Clone, Copy, Debug)]
pub struct ShutdownConfig {
    pub outgoing: Mode,
    pub request_timeout: f64,
    /// Hard overall CLOCK_MONOTONIC deadline in nanoseconds.
    pub deadline_ns: u64,
    pub guard: ShutdownGuard,
}

/// Owns exclusive access to the established session until the last unsubscribe
/// is acknowledged, failure is observed, or the host drops this handle.
pub struct StoppingEye<'a, T: ShutdownTransport> {
    driver: &'a mut EyeDriver,
    source: &'a mut T,
    requests: Option<&'a mut dyn ClockRequests>,
    shutdown: EyeShutdown<'a>,
}

impl EyeDriver {
    /// Submit the first unsubscribe. The existing inner/USB framer, including
    /// any incomplete message, is retained for subsequent acknowledgments.
    pub fn start_shutdown<'a, T: ShutdownTransport>(
        &'a mut self,
        source: &'a mut T,
        broker: &'a mut Broker,
        config: ShutdownConfig,
        now_ns: u64,
        requests: Option<&'a mut dyn ClockRequests>,
    ) -> std::result::Result<StoppingEye<'a, T>, DriverError> {
        if self.state != State::Streaming || self.stream.input.closed {
            return Err(Error::Closed.into());
        }
        if config.guard.device_control_busy {
            return Err(Error::Invalid("device control operation is pending").into());
        }
        if config.guard.calibration_busy || config.guard.calibration_active {
            return Err(Error::Invalid("calibration must be idle before eye shutdown").into());
        }
        if now_ns >= config.deadline_ns {
            return Err(Error::Invalid("eye shutdown deadline already expired").into());
        }
        let incoming = self.stream.input.framer.mode();
        if !compatible_modes(incoming, config.outgoing) {
            return Err(Error::Invalid(
                "eye shutdown channel differs from the established channel",
            )
            .into());
        }
        let subscriptions = self
            .stream
            .input
            .subscriptions
            .as_deref()
            .ok_or(Error::Invalid(
                "acknowledged shutdown requires established eye subscriptions",
            ))?;
        let shutdown = EyeShutdown::new(
            broker,
            subscriptions,
            config.outgoing,
            config.request_timeout,
            config.deadline_ns,
        )
        .map_err(DriverError::Shutdown)?;
        self.state = State::Stopping;
        let mut stop = StoppingEye {
            driver: self,
            source,
            requests,
            shutdown,
        };
        if let Err(cause) = stop.shutdown.begin(stop.source, seconds(now_ns)) {
            return Err(stop.fail(cause));
        }
        Ok(stop)
    }
}

impl<T: ShutdownTransport> StoppingEye<'_, T> {
    pub fn remaining(&self) -> &[u32] {
        self.shutdown.remaining()
    }

    pub fn stream(&self) -> &EyeStream {
        self.driver.stream()
    }

    /// Poll at most one bulk transfer up to the caller's turn deadline. During
    /// stop only the shutdown owner receives packets. No clock exchanges or
    /// new SDK publications are performed.
    pub fn poll(
        &mut self,
        now_ns: &mut impl FnMut() -> Result<u64>,
        deadline_ns: u64,
    ) -> std::result::Result<bool, DriverError> {
        match self.driver.state {
            State::Closed => return Ok(true),
            State::Stopping => {}
            _ => return Err(Error::Closed.into()),
        }
        match self.shutdown.poll(
            self.source,
            &mut self.driver.stream.input.framer,
            now_ns,
            deadline_ns,
        ) {
            Ok(true) => {
                self.retire(true)?;
                Ok(true)
            }
            Ok(false) => Ok(false),
            Err(cause) => Err(self.fail(cause)),
        }
    }

    /// Abandon a started stop without sending another command on the bus.
    /// An ambiguous stop cannot be handed to a reconnecting driver.
    pub fn abort(&mut self) -> std::result::Result<(), DriverError> {
        if self.driver.state == State::Stopping {
            self.shutdown.abort(self.source);
            self.retire(false)?;
        }
        Ok(())
    }

    fn retire(&mut self, acknowledged: bool) -> Result<()> {
        self.driver.state = State::Failed;
        if let Some(host) = self.requests.take() {
            self.driver.retire_clock_request(host);
        }
        self.driver.stream.close()?;
        if acknowledged {
            self.driver.state = State::Closed;
        }
        Ok(())
    }

    fn fail(&mut self, error: ShutdownError) -> DriverError {
        self.shutdown.abort(self.source);
        let cause = DriverError::Shutdown(error);
        match self.retire(false) {
            Ok(()) => cause,
            Err(cleanup) => DriverError::Cleanup {
                cause: Box::new(cause),
                cleanup,
            },
        }
    }
}

impl<T: ShutdownTransport> Drop for StoppingEye<'_, T> {
    fn drop(&mut self) {
        let _ = self.abort();
    }
}
