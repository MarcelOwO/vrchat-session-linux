//! One established eye generation owns calibration writes and gaze acquisition.
mod commands;
#[cfg(test)]
mod tests;

use super::{
    profile::{Profiles, Snapshot, StopRestore},
    server::{CommandResult, Control},
};
use crate::{
    eye_link::{send_request, RequestError, RequestTiming, SessionTransport},
    eye_stream::driver::DriverError,
    Error, Result,
};
use commands::{Command, Job};
use sranipal_core::{
    calibration::{status, Outcome, Reply, Session, State},
    control,
    wire::{
        broker::{Acceptance, Broker, Pending},
        Mode, Packet,
    },
};

struct Request {
    job: Job,
    wire: Pending,
}

pub(crate) struct Device {
    version: u32,
    timeout: f64,
    session: Session,
    profiles: Profiles,
    observed_active: Option<bool>,
    queued: Option<Command>,
    pending: Option<Request>,
    finished: Option<(Job, u32)>,
    deferred_stop: bool,
    stop_unsettled: bool,
    result: Option<CommandResult>,
}

impl Device {
    pub(crate) fn new(
        version: u32,
        timeout: f64,
        profiles: Profiles,
        observed_active: Option<bool>,
    ) -> Result<Self> {
        Ok(Self {
            version,
            timeout,
            session: Session::new(timeout)
                .map_err(|_| Error::Invalid("invalid calibration timeout"))?,
            profiles,
            observed_active,
            queued: None,
            pending: None,
            finished: None,
            deferred_stop: false,
            stop_unsettled: false,
            result: None,
        })
    }

    /// A queued command has not touched the tracker. A read inherits the
    /// previous calibration state; its loss cannot make an idle device uncertain.
    pub(crate) fn unresolved(&self) -> bool {
        self.stop_unsettled
            || match self.session.state() {
                State::Idle => false,
                State::Waiting => self
                    .session
                    .pending()
                    .is_none_or(|p| p.opcode != 1100 || p.previous_state != State::Idle),
                _ => true,
            }
    }

    pub(crate) fn busy(&self) -> bool {
        self.queued.is_some()
            || self.pending.is_some()
            || self.deferred_stop
            || self.finished.is_some()
    }

    /// Retire the shared broker ID before teardown. Never issue a replacement
    /// write for a request whose reply disappeared.
    pub(crate) fn retire(&mut self, broker: &mut Broker) -> bool {
        self.queued = None;
        if let Some(p) = self.pending.take() {
            broker.cancel(p.wire.identity);
            if p.job.operation().is_some() {
                self.session
                    .transport_failed("calibration generation ended");
            }
        }
        self.unresolved()
    }

    pub(crate) fn packet(
        &mut self,
        broker: &mut Broker,
        mode: Mode,
        packet: &Packet,
        now: f64,
    ) -> Result<()> {
        if matches!(mode, Mode::Platform(channel) if packet.direction & (1 << channel) == 0) {
            return Ok(());
        }
        let [kind, id, _, opcode, raw] = packet.message.words;
        if kind == 0x4e {
            self.profiles.observe(packet);
            if raw == 0 && matches!(opcode, 1040 | 1050) {
                self.observed_active = Some(opcode == 1040);
            }
            return Ok(());
        }
        if kind != 0x52
            || !self
                .pending
                .as_ref()
                .is_some_and(|r| (r.wire.identity, r.wire.opcode) == (id, opcode))
        {
            return Ok(());
        }
        let accepted = broker
            .accept(id, opcode, now)
            .map_err(|_| Error::Invalid("invalid calibration clock"))?;
        let request = self.pending.take().unwrap();
        if !matches!(accepted, Acceptance::Accepted(_)) {
            self.fail_pending(request.job, "Calibration request expired or was retired");
            return Ok(());
        }
        if matches!(request.job, Job::QueryState) {
            let result = commands::tracker_state(raw, &packet.message.payload);
            self.result = Some(match result {
                Ok(state) => result_record(
                    match state {
                        Some(true) => 6,
                        Some(false) => 7,
                        None => 8,
                    },
                    None,
                    None,
                ),
                Err(detail) => failed(2, None, detail),
            });
        } else {
            match self
                .session
                .accept(id, opcode, raw, &packet.message.payload, now)
            {
                Ok(_) if matches!(request.job, Job::Read(..) | Job::Sdk(Command::Stop)) => {
                    if matches!(request.job, Job::Sdk(Command::Stop)) {
                        if raw == 0 {
                            self.stop_unsettled = true;
                        } else if self
                            .session
                            .last_reply()
                            .is_some_and(Reply::stop_reported_inactive)
                        {
                            // Stop reported that calibration was already inactive.
                            self.observed_active = Some(false);
                            self.stop_unsettled = false;
                        }
                    }
                    // The rest of this USB read can contain a newer profile ID.
                    self.finished = Some((request.job, raw));
                }
                Ok(_) => self.finish_reply(request.job, raw),
                Err(error) => self.fail_pending(request.job, &error.to_string()),
            }
        }
        Ok(())
    }

    fn fail_pending(&mut self, job: Job, detail: &str) {
        if self.session.pending().is_some() {
            self.session.transport_failed(detail);
        }
        match job {
            Job::Read(snapshot, explicit) => {
                let _ = self.profiles.finish_read(snapshot, Err(detail.into()));
                if explicit {
                    self.result = Some(failed(2, None, detail));
                }
            }
            Job::QueryState => self.result = Some(failed(2, None, detail)),
            Job::StopRestore => self.result = Some(failed(3, Some(0), detail)),
            _ => self.result = Some(failed(3, None, detail)),
        }
    }

    fn finish_reply(&mut self, job: Job, raw: u32) {
        match job {
            Job::Read(snapshot, explicit) => {
                let blob = match self.session.last_result() {
                    Some(Outcome::Blob(bytes)) => Ok(bytes.clone()),
                    _ => Err(format!("Calibration retrieve returned {raw}")),
                };
                let saved = self.profiles.finish_read(snapshot, blob);
                if explicit {
                    self.result = Some(match saved {
                        Ok(()) => result_record(1, Some(raw), None),
                        // Preserve an acknowledged device error from an explicit retrieve.
                        Err(_) if raw != 0 => result_record(1, Some(raw), None),
                        Err(detail) => failed(2, Some(raw), detail),
                    });
                }
            }
            Job::StopRestore => {
                let htc = status::htc_error_from_stop_restore_response(raw);
                let mut result = result_record(1, Some(0), Some(htc));
                result.followup = Some(raw);
                self.stop_unsettled = htc != 0;
                self.result = Some(result);
            }
            Job::Sdk(Command::Stop) if raw == 0 => self.deferred_stop = true,
            job => {
                let code = status::htc_error_from_calibration_response(job.opcode(), raw)
                    .ok()
                    .flatten();
                let mut result = result_record(1, Some(raw), code);
                result.stop_reported_inactive = matches!(job, Job::Sdk(Command::Stop))
                    && self
                        .session
                        .last_reply()
                        .is_some_and(Reply::stop_reported_inactive);
                self.result = Some(result);
            }
        }
    }

    pub(crate) fn advance(
        &mut self,
        source: &mut impl SessionTransport,
        broker: &mut Broker,
        mode: Mode,
        now: f64,
        deadline: f64,
    ) -> std::result::Result<(), DriverError> {
        if self
            .pending
            .as_ref()
            .is_some_and(|r| now >= r.wire.deadline)
        {
            let r = self.pending.take().unwrap();
            broker.cancel(r.wire.identity);
            self.fail_pending(r.job, "Calibration command timed out");
        }
        if self.pending.is_some() {
            return Ok(());
        }
        if let Some((job, raw)) = self.finished.take() {
            self.finish_reply(job, raw);
        }
        let job = if let Some(snapshot) = self.next_changed() {
            Job::Read(snapshot, false)
        } else if self.deferred_stop {
            self.deferred_stop = false;
            match self.profiles.stop_restore() {
                Ok(StopRestore::Apply(bytes)) => {
                    return self.begin(
                        Job::StopRestore,
                        &bytes,
                        source,
                        broker,
                        mode,
                        (now, deadline),
                    )
                }
                Ok(StopRestore::NoChange(detail)) => {
                    self.stop_unsettled = false;
                    let mut result = result_record(1, Some(0), Some(0));
                    result.detail = detail;
                    self.result = Some(result);
                    return Ok(());
                }
                Err(detail) => {
                    self.result = Some(failed(2, Some(0), detail));
                    return Ok(());
                }
            }
        } else if let Some(command) = self.queued.take() {
            match self.prepare(command) {
                Ok(Some((job, args))) => {
                    return self.begin(job, &args, source, broker, mode, (now, deadline))
                }
                Ok(None) => return Ok(()),
                Err(detail) => {
                    self.result = Some(failed(
                        if self.session.state() == State::Uncertain {
                            3
                        } else {
                            2
                        },
                        None,
                        detail,
                    ));
                    return Ok(());
                }
            }
        } else {
            return Ok(());
        };
        self.begin(job, &[], source, broker, mode, (now, deadline))
    }

    fn next_changed(&mut self) -> Option<Snapshot> {
        if matches!(self.session.state(), State::Idle | State::Active) {
            self.profiles.next_changed()
        } else {
            None
        }
    }

    fn prepare(&mut self, command: Command) -> std::result::Result<Option<(Job, Vec<u8>)>, String> {
        let job = match command {
            Command::Reconcile(active) => {
                if self.session.state() != State::Uncertain {
                    return Err("Calibration state changed before reconciliation".into());
                }
                self.session.reconcile(active).map_err(|e| e.to_string())?;
                self.stop_unsettled = active;
                self.result = Some(result_record(5, None, None));
                return Ok(None);
            }
            Command::Query => Job::QueryState,
            Command::Save => Job::Read(self.profiles.explicit_snapshot()?, true),
            Command::Restore => {
                if self.session.state() != State::Idle || self.observed_active == Some(true) {
                    return Err("Local profile restore requires idle calibration".into());
                }
                if let Some(bytes) = self.profiles.explicit_restore()? {
                    return Ok(Some((Job::ExplicitRestore, bytes)));
                }
                self.result = Some(result_record(9, None, None));
                return Ok(None);
            }
            other => Job::Sdk(other),
        };
        let args = command.arguments();
        Ok(Some((job, args)))
    }

    fn begin(
        &mut self,
        job: Job,
        args: &[u8],
        source: &mut impl SessionTransport,
        broker: &mut Broker,
        mode: Mode,
        (now, deadline): (f64, f64),
    ) -> std::result::Result<(), DriverError> {
        let op = job.operation();
        let opcode = job.opcode();
        if let Some(op) = op {
            if let Err(error) = self.session.check(op) {
                self.reject(job, error.to_string(), None);
                return Ok(());
            }
        }
        if self.version < 0x10004 && matches!(opcode, 1031 | 1470 | 1490) {
            let htc = matches!(opcode, 1031 | 1470).then_some(1018);
            self.reject(
                job,
                "Calibration command unsupported by negotiated protocol".into(),
                htc,
            );
            return Ok(());
        }
        let body = match control::command_payload(opcode, args) {
            Ok(body) => body,
            Err(error) => {
                self.reject(job, format!("Invalid calibration command: {error:?}"), None);
                return Ok(());
            }
        };
        let id = match broker.next_identity() {
            Ok(id) => id,
            Err(error) => {
                self.reject(
                    job,
                    format!("Calibration request ID unavailable: {error:?}"),
                    None,
                );
                return Ok(());
            }
        };
        // The session and USB broker use the same request identity. Both the state
        // preflight and payload construction complete before the first write.
        if let Some(op) = op {
            self.session
                .begin(op, opcode, Some(id), &body, now)
                .map_err(|_| Error::Invalid("invalid calibration transaction"))?;
        }
        match send_request(
            source,
            broker,
            mode,
            opcode,
            body,
            RequestTiming {
                now,
                timeout: self.timeout,
                deadline,
            },
        ) {
            Ok(wire) => self.pending = Some(Request { job, wire }),
            Err(error) => {
                broker.cancel(id);
                self.fail_pending(job, "Calibration transfer did not complete");
                source.close();
                return Err(match error {
                    RequestError::Usb(error) => DriverError::Usb(error),
                    _ => Error::Invalid("calibration request write did not complete").into(),
                });
            }
        }
        Ok(())
    }

    fn reject(&mut self, job: Job, detail: String, htc: Option<i32>) {
        if let Job::Read(snapshot, explicit) = job {
            let _ = self.profiles.finish_read(snapshot, Err(detail.clone()));
            if !explicit {
                return;
            }
        }
        let mut error = failed(
            if self.session.state() == State::Uncertain {
                3
            } else {
                2
            },
            matches!(job, Job::StopRestore).then_some(0),
            detail,
        );
        error.htc = htc;
        self.result = Some(error);
    }
}

impl Control for Device {
    fn submit(&mut self, command: i32, point: [f32; 3]) -> std::result::Result<(), i32> {
        let cmd = Command::parse(command, point)?;
        if self.result.is_some()
            || self.queued.is_some()
            || self.deferred_stop
            || self.pending.as_ref().is_some_and(|p| !p.job.background())
            || self
                .finished
                .as_ref()
                .is_some_and(|(job, _)| !job.background())
        {
            return Err(1017);
        }
        if matches!(cmd, Command::Reconcile(_)) && self.session.state() != State::Uncertain {
            return Err(1017);
        }
        self.queued = Some(cmd);
        Ok(())
    }

    fn take_result(&mut self) -> Option<CommandResult> {
        self.result.take()
    }
    fn can_release(&self) -> bool {
        !self.busy() && self.session.state() == State::Idle
    }
    fn released(&mut self) {
        self.stop_unsettled = false;
    }
}

fn result_record(outcome: i32, raw: Option<u32>, htc: Option<i32>) -> CommandResult {
    CommandResult {
        outcome,
        raw,
        htc,
        detail: None,
        followup: None,
        stop_reported_inactive: false,
    }
}
fn failed(outcome: i32, raw: Option<u32>, detail: impl Into<String>) -> CommandResult {
    CommandResult {
        detail: Some(detail.into()),
        ..result_record(outcome, raw, None)
    }
}
