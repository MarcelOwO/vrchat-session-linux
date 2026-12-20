use super::*;

const INTERVAL: f64 = 5.0;

#[test]
fn periodic_deadline_counts_from_transfer_completion_and_includes_equality() {
    let mut s = Schedule::default();
    assert!(s.begin(12., None, false).unwrap());
    assert_eq!(s.finish(Outcome::Accepted, 12.2, INTERVAL, 1), Ok(None));
    assert_eq!(s.next_sync, Some(17.2));
    assert!(!s.begin(17.19999, None, false).unwrap());
    assert!(s.begin(17.2, None, false).unwrap());
    assert_eq!(s.finish(Outcome::NotSubmitted, 20., INTERVAL, 1), Ok(None));
    assert_eq!(s.next_sync, Some(17.2));
    assert!(s.begin(20., None, false).unwrap());
    assert_eq!(s.finish(Outcome::NoSample, 20., INTERVAL, 1), Ok(None));
    assert_eq!(s.next_sync, Some(25.));
}

#[test]
fn sdk_waiter_gets_success_on_slow_exchange_and_unavailable_on_deferral() {
    for (outcome, sdk, rejected) in [
        (Outcome::Accepted, 0, false),
        (Outcome::Slow, 0, true),
        (Outcome::NotSubmitted, 13, false),
        (Outcome::NoSample, -1, true),
    ] {
        let mut s = Schedule {
            next_sync: Some(45.),
            pending: None,
        };
        assert!(s.begin(2., Some(1), true).unwrap());
        assert_eq!(
            s.finish(outcome, 3., INTERVAL, 1),
            Ok(Some(Completion {
                token: 1,
                status: sdk
            }))
        );
        assert!(s.pending.is_none());
        assert_eq!(outcome.rejected(), rejected);
        assert_eq!(
            s.next_sync,
            Some(if outcome == Outcome::NotSubmitted {
                45.
            } else {
                8.
            })
        );
    }
}

#[test]
fn replace_expired_waiter_resets_retry_count_and_cancel_keeps_periodic_due() {
    let mut s = Schedule {
        next_sync: Some(100.),
        pending: None,
    };
    assert!(s.begin(1., Some(17), true).unwrap());
    assert_eq!(s.finish(Outcome::NoSample, 1., INTERVAL, 2), Ok(None));
    assert_eq!(
        s.pending,
        Some(Request {
            token: 17,
            attempts: 1
        })
    );
    assert!(s.begin(2., Some(18), true).unwrap());
    assert_eq!(
        s.pending,
        Some(Request {
            token: 18,
            attempts: 0
        })
    );
    assert_eq!(s.finish(Outcome::NoSample, 2., INTERVAL, 2), Ok(None));
    assert!(!s.begin(3., None, false).unwrap());
    assert!(s.pending.is_none());
    assert!(s.begin(7., Some(19), false).unwrap());
    assert_eq!(s.finish(Outcome::Accepted, 7., INTERVAL, 2), Ok(None));
}

#[test]
fn control_budget_exhaustion_gives_bulk_input_a_turn_before_any_retry() {
    let mut s = Schedule::default();
    let mut now = 0.;
    let mut poll_due = false;
    let mut retries = Vec::new();
    for attempt in 1..=999 {
        assert_eq!(
            pump_action(true, poll_due, now, now + 1.),
            Ok(PumpAction::Sync)
        );
        assert!(s.begin(now, (attempt == 1).then_some(5), true).unwrap());
        let deadline = now + 1.;
        now = deadline;
        retries.push(s.finish(Outcome::NoSample, now, INTERVAL, 999).unwrap());
        poll_due = true;
        assert_eq!(
            pump_action(true, poll_due, now, deadline),
            Ok(PumpAction::Wait)
        );
        assert_eq!(
            pump_action(true, poll_due, now, deadline + 1.),
            Ok(PumpAction::Poll)
        );
        poll_due = false;
    }
    assert!(retries[..998].iter().all(Option::is_none));
    assert_eq!(
        retries[998],
        Some(Completion {
            token: 5,
            status: -1
        })
    );
    assert!(s.pending.is_none());
    assert_eq!(
        pump_action(false, false, 0., f64::INFINITY),
        Ok(PumpAction::Poll)
    );
    assert_eq!(pump_action(true, false, 100., 99.), Ok(PumpAction::Wait));
}

#[test]
fn selected_sample_age_exact_at_us_boundary_even_when_large_or_fractional() {
    assert_eq!(gate(false, None, 4, None), Ok(Gate::Unsynchronized));
    assert_eq!(gate(true, None, 4, None), Ok(Gate::Allow));
    assert_eq!(gate(true, None, 4, Some(1.)), Ok(Gate::Stale));
    assert_eq!(gate(true, Some(10), 9, Some(1.)), Ok(Gate::Stale));
    for (delta, expected) in [
        (0, Gate::Allow),
        (500_000, Gate::Allow),
        (500_001, Gate::Stale),
    ] {
        assert_eq!(gate(true, Some(20), 20 + delta, Some(0.5)), Ok(expected));
    }
    assert_eq!(gate(true, Some(0), 0, Some(0.0000001)), Ok(Gate::Allow));
    assert_eq!(gate(true, Some(0), 1, Some(0.0000001)), Ok(Gate::Stale));
    let big = 1u64 << 53;
    let max_age = big as f64 / 1_000_000.;
    assert_eq!(gate(true, Some(0), big, Some(max_age)), Ok(Gate::Allow));
    assert_eq!(gate(true, Some(0), big + 1, Some(max_age)), Ok(Gate::Stale));
    assert_eq!(
        gate(true, Some(0), u64::MAX, Some(f64::MAX)),
        Ok(Gate::Allow)
    );
}

#[test]
fn invalid_input_preserves_schedule() {
    let original = Schedule {
        pending: Some(Request {
            token: 7,
            attempts: 12,
        }),
        next_sync: Some(42.),
    };
    let mut s = original;
    assert_eq!(s.begin(0., Some(0), true), Err(Error::InvalidToken));
    assert_eq!(s.begin(f64::NAN, Some(8), true), Err(Error::InvalidTime));
    for value in [f64::NAN, f64::INFINITY, -1., 0.] {
        assert_eq!(
            s.finish(Outcome::Slow, 1., value, 999),
            Err(Error::InvalidInterval)
        );
        assert_eq!(
            gate(true, Some(0), 0, Some(value)),
            Err(Error::InvalidInterval)
        );
    }
    for limit in [0, 1000, u32::MAX] {
        assert_eq!(
            s.finish(Outcome::NoSample, 1., 5., limit),
            Err(Error::InvalidAttempts)
        );
    }
    assert_eq!(s, original);
    let mut bad = Schedule {
        pending: Some(Request {
            token: 1,
            attempts: 999,
        }),
        ..s
    };
    assert_eq!(bad.begin(1., Some(9), true), Err(Error::InvalidAttempts));
    assert_eq!(bad.pending.unwrap().token, 1);
}
