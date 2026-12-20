use super::*;

fn ack(session: &mut Session) {
    let pending = session.pending().unwrap();
    assert_eq!(
        session.accept(pending.message_id, pending.opcode, 0, &[], 1.0),
        Ok(true)
    );
}

fn open(session: &mut Session) {
    session
        .begin(Operation::Start, 1010, None, &[], 0.0)
        .unwrap();
    ack(session);
}

fn typed_uint(value: u32) -> Vec<u8> {
    let mut body = vec![2, 0, 0, 0, 4];
    body.extend(value.to_be_bytes());
    body
}

fn point_args(dimensions: usize, eyes: u32) -> Vec<u8> {
    let mut args = Vec::new();
    for i in 0..dimensions {
        args.extend((0.5 * i as f32).to_le_bytes());
    }
    args.extend(eyes.to_le_bytes());
    args
}

#[test]
fn all_operations_accept_their_protocol_forms_and_restore_state() {
    let mut session = Session::new(30.0).unwrap();
    open(&mut session);
    for (operation, opcode, args) in [
        (Operation::Collect, 1030, point_args(2, 3)),
        (Operation::Collect, 1031, point_args(3, 1)),
        (Operation::Collect, 1032, point_args(2, 2)),
        (Operation::Discard, 1080, point_args(2, 1)),
        (Operation::Discard, 1081, point_args(3, 2)),
        (Operation::Compute, 1070, Vec::new()),
        (Operation::Compute, 1071, Vec::new()),
        (Operation::Clear, 1060, Vec::new()),
        (Operation::RetrieveChangedProfile, 1100, Vec::new()),
        (Operation::Stop, 1020, Vec::new()),
        (Operation::Retrieve, 1100, Vec::new()),
        (Operation::RetrieveChangedProfile, 1100, Vec::new()),
        (Operation::Apply, 1110, vec![1, 0, 5]),
        (Operation::SetLensConfiguration, 1470, vec![0; 24]),
    ] {
        let command = control::command_payload(opcode, &args).unwrap();
        let state_before = session.state();
        let id = session.next_id();
        session
            .begin(operation, opcode, None, &command, 0.0)
            .unwrap();
        assert_eq!(session.state(), State::Waiting);
        let pending = session.pending().unwrap();
        assert_eq!(pending.operation, operation);
        assert_eq!(pending.payload, command);
        assert_eq!(pending.previous_state, state_before);
        assert_eq!(pending.deadline, 30.0);
        assert_eq!(session.reply_for(id, opcode), Ok(None));

        let (reply, outcome) = match opcode {
            1032 | 1071 => (typed_uint(u32::MAX), Outcome::PerEye(u32::MAX)),
            1100 => (
                control::command_payload(1110, b"\0profile").unwrap(),
                Outcome::Blob(b"\0profile".to_vec()),
            ),
            _ => (Vec::new(), Outcome::Ack),
        };
        assert_eq!(session.accept(id, opcode, 0, &reply, 1.0), Ok(true));
        assert_eq!(session.last_result(), Some(&outcome));
        assert!(session.pending().is_none());
        assert_eq!(
            session.reply_for(id, opcode).unwrap().unwrap().payload,
            reply
        );
        let expected = if operation == Operation::Stop {
            State::Idle
        } else {
            state_before
        };
        assert_eq!(session.state(), expected);
    }
}

#[test]
fn state_admission_precedes_mutation_and_both_read_operations_are_distinct() {
    let mut session = Session::new(5.0).unwrap();
    for (op, opcode) in [
        (Operation::Stop, 1020),
        (Operation::Clear, 1060),
        (Operation::Compute, 1071),
        (Operation::Discard, 1080),
        (Operation::Collect, 1032),
    ] {
        assert_eq!(
            session.begin(op, opcode, None, &[], 0.0),
            Err(Error::Unavailable(op, State::Idle))
        );
    }
    assert_eq!(session.next_id(), 1);
    open(&mut session);
    for op in [
        Operation::Retrieve,
        Operation::SetLensConfiguration,
        Operation::Apply,
        Operation::Start,
    ] {
        assert_eq!(
            session.check(op),
            Err(Error::Unavailable(op, State::Active))
        );
    }
    session
        .begin(Operation::RetrieveChangedProfile, 1100, None, &[], 1.0)
        .unwrap();
    assert_eq!(session.reconcile(false), Err(Error::ReconcilePending));
    assert_eq!(
        session.check(Operation::Stop),
        Err(Error::Unavailable(Operation::Stop, State::Waiting))
    );
    assert_eq!(session.reply_for(1, 1010), Err(Error::NoMatchingReply));
}

#[test]
fn matching_precedes_deadline_and_late_writes_require_reconciliation() {
    let mut session = Session::new(4.0).unwrap();
    session
        .begin(Operation::Start, 1010, Some(63), &[], 1.0)
        .unwrap();
    for (id, opcode) in [(12, 1010), (63, 1110)] {
        assert_eq!(
            session.accept(id, opcode, 0, &[], 6.0),
            Err(Error::Unrelated)
        );
    }
    assert_eq!(session.reply_for(63, 1010), Ok(None));
    assert!(!session.expire(4.999));
    assert_eq!(session.accept(63, 1010, 0, &[], 5.0), Err(Error::Expired));
    assert!(!session.expire(6.0));
    assert_eq!(session.state(), State::Uncertain);
    assert_eq!(session.accept(63, 1010, 0, &[], 6.0), Err(Error::NoPending));
    assert_eq!(session.reply_for(63, 1010), Err(Error::NoMatchingReply));
    assert_eq!(
        session.check(Operation::Start),
        Err(Error::Unavailable(Operation::Start, State::Uncertain))
    );
    session.reconcile(true).unwrap();
    assert_eq!(session.state(), State::Active);
}

#[test]
fn bad_ack_stays_pending_and_error_status_preserves_raw_reply() {
    let mut session = Session::new(5.0).unwrap();
    session
        .begin(Operation::Start, 1010, None, &[], 2.0)
        .unwrap();
    assert_eq!(
        session.accept(1, 1010, 0, &[1], 3.0),
        Err(Error::InvalidBody(control::Error::Trailing))
    );
    assert_eq!(session.reply_for(1, 1010), Ok(None));
    assert_eq!(session.accept(1, 1010, 0xaabb, &[0xff], 4.0), Ok(false));
    assert_eq!(session.last_result(), Some(&Outcome::DeviceError(0xaabb)));
    assert_eq!(session.state(), State::Idle);
    assert_eq!(session.last_reply().unwrap().payload, [0xff]);

    open(&mut session);
    session
        .begin(Operation::Stop, 1020, None, &[], 3.0)
        .unwrap();
    assert_eq!(session.accept(3, 1020, 1, &[], 5.0), Ok(false));
    assert_eq!(session.state(), State::Active);
}

#[test]
fn failed_profile_reads_restore_context_clear_stale_results_and_remember_why() {
    for active in [false, true] {
        let mut session = Session::new(5.0).unwrap();
        session.reconcile(active).unwrap();
        let previous = session.state();
        for (step, expected_detail) in [
            (
                0,
                "Unusable calibration profile response: Truncated typed value",
            ),
            (1, "Calibration profile retrieval timed out"),
            (2, "read endpoint closed"),
        ] {
            session
                .begin(Operation::RetrieveChangedProfile, 1100, None, &[], 1.0)
                .unwrap();
            let id = session.pending().unwrap().message_id;
            assert!(session.failed_read().is_none());
            match step {
                0 => assert_eq!(
                    session.accept(id, 1100, 0, &[0x15], 2.0),
                    Err(Error::InvalidRead(expected_detail.to_string()))
                ),
                1 => assert_eq!(session.accept(id, 1100, 0, &[], 6.0), Err(Error::Expired)),
                _ => session.transport_failed(expected_detail),
            }
            assert_eq!(session.state(), previous);
            assert!(session.pending().is_none());
            assert!(session.last_reply().is_none());
            assert!(session.last_result().is_none());
            assert_eq!(
                session.reply_for(id, 1100),
                Err(Error::FailedRead(expected_detail.to_string()))
            );
            assert_eq!(session.reply_for(id, 1110), Err(Error::NoMatchingReply));
        }
    }
}

#[test]
fn reset_clears_responses_and_does_not_reuse_auto_identity() {
    let mut session = Session::new(5.0).unwrap();
    open(&mut session);
    session.disconnect();
    assert_eq!(session.generation(), 1);
    assert_eq!(session.state(), State::Disconnected);
    assert_eq!(session.reply_for(1, 1010), Err(Error::NoMatchingReply));
    assert!(session.last_result().is_none());
    session.reconcile(false).unwrap();

    session.next_id = u32::MAX;
    session
        .begin(Operation::Start, 1010, Some(7), &[], 1.0)
        .unwrap();
    assert_eq!(session.next_id(), u32::MAX);
    session.disconnect();
    assert!(session.pending().is_none());
    assert_eq!(session.generation(), 2);
    session.reconcile(false).unwrap();
    session
        .begin(Operation::Start, 1010, None, &[], 1.0)
        .unwrap();
    assert_eq!(session.next_id(), 1);
    assert_eq!(session.pending().unwrap().message_id, u32::MAX);
    ack(&mut session);
    session.reconcile(false).unwrap();
    session
        .begin(Operation::Start, 1010, None, &[], 1.0)
        .unwrap();
    assert_eq!(session.pending().unwrap().message_id, 1);
}

#[test]
fn invalid_requests_and_protocol_result_limits() {
    for timeout in [0.0, -1.0, f64::NAN, f64::INFINITY] {
        assert_eq!(Session::new(timeout).unwrap_err(), Error::InvalidTimeout);
    }
    let mut session = Session::new(5.0).unwrap();
    assert_eq!(
        session.begin(Operation::Start, 1010, Some(0), &[], 1.0),
        Err(Error::InvalidCommand)
    );
    assert_eq!(
        session.begin(Operation::Start, 1020, None, &[], 1.0),
        Err(Error::InvalidCommand)
    );
    assert_eq!(
        session.begin(Operation::Start, 1010, None, &[], f64::NAN),
        Err(Error::InvalidTime)
    );
    assert_eq!(session.next_id(), 1);
    assert!(session.pending().is_none());
    let oversized = vec![0; control::MAX_PAYLOAD + 1];
    assert_eq!(
        session.begin(Operation::Apply, 1110, None, &oversized, 0.0),
        Err(Error::InvalidCommand)
    );
    session
        .begin(Operation::Retrieve, 1100, None, &[], 0.0)
        .unwrap();
    assert!(matches!(
        session.accept(1, 1100, 9, &oversized, 1.0),
        Err(Error::InvalidRead(_))
    ));

    let max_blob = vec![0xa5; control::MAX_BLOB];
    let encoded = control::command_payload(1110, &max_blob).unwrap();
    session
        .begin(Operation::Retrieve, 1100, None, &[], 0.0)
        .unwrap();
    assert_eq!(session.accept(2, 1100, 0, &encoded, 1.0), Ok(true));
    assert_eq!(session.last_result(), Some(&Outcome::Blob(max_blob)));
    let empty_blob = [0x15, 0, 0, 0, 4, 0, 0, 0, 0];
    session
        .begin(Operation::Retrieve, 1100, None, &[], 0.0)
        .unwrap();
    assert_eq!(session.accept(3, 1100, 0, &empty_blob, 1.0), Ok(true));
    assert_eq!(session.last_result(), Some(&Outcome::Blob(Vec::new())));
}

#[test]
fn per_eye_values_are_preserved_independent_of_the_sdk_projection() {
    for (raw, projected) in [(0, 3), (1, 1), (2, 2), (3, 3), (u32::MAX, 3)] {
        let value = Outcome::decode(1071, 0, &typed_uint(raw)).unwrap();
        assert_eq!(value, Outcome::PerEye(raw));
        assert_eq!(value.platform_per_eye_result(), Some(projected));
    }
    assert_eq!(Outcome::DeviceError(1).platform_per_eye_result(), None);
}
