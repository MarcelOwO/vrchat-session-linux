//! Stateless FFI for the host scheduler. The scheduler sees no USB handles.
use sranipal_core::eye_clock::{self, Completion, Outcome, Request, Schedule};

#[derive(Clone, Copy)]
#[repr(C)]
pub struct ClockSchedule {
    next_sync: f64,
    pending_token: u64,
    pending_attempts: u32,
    has_next_sync: u32,
}

impl ClockSchedule {
    fn decode(self) -> Option<Schedule> {
        let has_next = flag(self.has_next_sync)?;
        if self.pending_token == 0 && self.pending_attempts != 0 {
            return None;
        }
        Some(Schedule {
            next_sync: has_next.then_some(self.next_sync),
            pending: (self.pending_token != 0).then_some(Request {
                token: self.pending_token,
                attempts: self.pending_attempts,
            }),
        })
    }
}

impl From<Schedule> for ClockSchedule {
    fn from(s: Schedule) -> Self {
        Self {
            next_sync: s.next_sync.unwrap_or_default(),
            has_next_sync: u32::from(s.next_sync.is_some()),
            pending_token: s.pending.map_or(0, |p| p.token),
            pending_attempts: s.pending.map_or(0, |p| p.attempts),
        }
    }
}

#[repr(C)]
pub struct Decision {
    schedule: ClockSchedule,
    completion_token: u64,
    completion_status: i32,
    due: u32,
}

fn flag(raw: u32) -> Option<bool> {
    match raw {
        0 => Some(false),
        1 => Some(true),
        _ => None,
    }
}

unsafe fn decide(
    schedule: *const ClockSchedule,
    out: *mut Decision,
    action: impl FnOnce(&mut Schedule) -> Option<(Option<Completion>, bool)>,
) -> i32 {
    if schedule.is_null() || !schedule.is_aligned() || out.is_null() || !out.is_aligned() {
        return 1;
    }
    // Read once, before writing: callers can reuse storage across decisions.
    let Some(mut schedule) = schedule.read().decode() else {
        return 1;
    };
    let Some((finished, due)) = action(&mut schedule) else {
        return 1;
    };
    let (completion_token, completion_status) = finished.map_or((0, 0), |c| (c.token, c.status));
    out.write(Decision {
        schedule: schedule.into(),
        completion_token,
        completion_status,
        due: u32::from(due),
    });
    0
}

/// # Safety
/// Arguments point to aligned, readable/writable structures as specified in
/// sranipal_eye_clock.h. They may overlap; no concurrent mutations.
#[no_mangle]
pub unsafe extern "C" fn srl_eye_clock_begin(
    schedule: *const ClockSchedule,
    now: f64,
    new_token: u64,
    waiting: u32,
    out: *mut Decision,
) -> i32 {
    decide(schedule, out, |s| {
        let due = s
            .begin(now, (new_token != 0).then_some(new_token), flag(waiting)?)
            .ok()?;
        Some((None, due))
    })
}

/// # Safety
/// Same caller memory requirements as srl_eye_clock_begin.
#[no_mangle]
pub unsafe extern "C" fn srl_eye_clock_finish(
    schedule: *const ClockSchedule,
    outcome: u32,
    now: f64,
    interval: f64,
    attempt_limit: u32,
    out: *mut Decision,
) -> i32 {
    decide(schedule, out, |s| {
        let outcome = match outcome {
            0 => Outcome::Accepted,
            1 => Outcome::Slow,
            2 => Outcome::NoSample,
            3 => Outcome::NotSubmitted,
            _ => return None,
        };
        let completion = s.finish(outcome, now, interval, attempt_limit).ok()?;
        Some((completion, false))
    })
}

#[no_mangle]
pub extern "C" fn srl_eye_clock_gate(
    has_offset: u32,
    has_selected: u32,
    selected_after_us: u64,
    now_us: u64,
    has_max_age: u32,
    max_age: f64,
) -> i32 {
    let (Some(has_offset), Some(has_selected), Some(has_max_age)) =
        (flag(has_offset), flag(has_selected), flag(has_max_age))
    else {
        return -1;
    };
    eye_clock::gate(
        has_offset,
        has_selected.then_some(selected_after_us),
        now_us,
        has_max_age.then_some(max_age),
    )
    .map_or(-1, |g| g as i32)
}

#[no_mangle]
pub extern "C" fn srl_eye_clock_pump(
    streaming: u32,
    poll_due: u32,
    now: f64,
    deadline: f64,
) -> i32 {
    let (Some(streaming), Some(poll_due)) = (flag(streaming), flag(poll_due)) else {
        return -1;
    };
    eye_clock::pump_action(streaming, poll_due, now, deadline).map_or(-1, |a| a as i32)
}
