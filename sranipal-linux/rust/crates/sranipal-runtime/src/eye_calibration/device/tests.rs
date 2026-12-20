use super::*;
use crate::eye_startup::StartupCalibrationStatus;
use sranipal_core::wire::Message;

#[derive(Default)]
struct Bus {
    writes: Vec<Message>,
    short: bool,
    closed: bool,
}

impl SessionTransport for Bus {
    fn write_bulk(&mut self, bytes: &[u8], _deadline: f64) -> sranipal_usb::Result<usize> {
        self.writes.push(Message::decode(bytes).unwrap());
        Ok(bytes.len() - usize::from(self.short))
    }
    fn read_bulk(&mut self, _: f64) -> sranipal_usb::Result<Option<Vec<u8>>> {
        unreachable!()
    }
    fn close_channel(&mut self, _: u32, _: f64) -> sranipal_usb::Result<()> {
        unreachable!()
    }
    fn close(&mut self) {
        self.closed = true;
    }
}

struct Fixture {
    owner: Device,
    broker: Broker,
    bus: Bus,
    now: f64,
}

impl Fixture {
    fn new(version: u32) -> Self {
        let startup = StartupCalibrationStatus {
            outcome: "disabled",
            rejection_status: None,
            write_pending: false,
            device_profile_id: None,
            profile_generation: 0,
            startup_profile_generation: None,
            device_calibration_active: None,
        };
        let profiles = Profiles::new("fixture".into(), None, &startup);
        Self {
            owner: Device::new(version, 1., profiles, None).unwrap(),
            broker: Broker::new(3).unwrap(),
            bus: Bus::default(),
            now: 1.,
        }
    }

    fn advance(&mut self) {
        self.owner
            .advance(
                &mut self.bus,
                &mut self.broker,
                Mode::Service,
                self.now,
                self.now + 0.25,
            )
            .unwrap();
    }
    fn submit(&mut self, command: i32) {
        self.owner.submit(command, [0.; 3]).unwrap();
        self.advance();
    }
    fn response(&mut self, id: u32, opcode: u32, raw: u32, body: Vec<u8>, mask: u32) {
        self.owner
            .packet(
                &mut self.broker,
                Mode::Platform(0),
                &Packet {
                    direction: mask,
                    message: Message {
                        words: [0x52, id, 0, opcode, raw],
                        payload: body,
                    },
                },
                self.now,
            )
            .unwrap();
    }
    fn result(&mut self, outcome: i32, raw: Option<u32>, htc: Option<i32>) {
        let r = self.owner.take_result().unwrap();
        assert_eq!((r.outcome, r.raw, r.htc), (outcome, raw, htc));
    }
}

#[test]
fn commands_share_the_link_broker_and_require_their_exact_acknowledgement() {
    let mut f = Fixture::new(0x10008);
    // Another piece of the established session already used an ID.
    f.broker.commit(1, 1610, 0., 10.).unwrap();
    f.submit(8);
    assert_eq!(f.bus.writes[0].words, [0x51, 2, 0, 1010, 0]);
    assert_eq!(f.owner.submit(9, [0.; 3]), Err(1017));
    f.response(1, 1610, 0, vec![], 1);
    f.response(2, 1020, 0, vec![], 1);
    f.response(2, 1010, 0, vec![], 2);
    f.advance();
    assert!(f.owner.take_result().is_none() && f.owner.unresolved());
    assert_eq!(f.broker.info().2, 2);
    f.response(2, 1010, 0, vec![], 1);
    f.advance();
    assert_eq!(f.owner.submit(10, [0.; 3]), Err(1017));
    f.result(1, Some(0), Some(0));
    assert_eq!(f.broker.info().2, 1);
    assert!(!f.owner.can_release());
    f.submit(10);
    f.response(3, 1031, 0x20000508, vec![], 1);
    f.advance();
    f.result(1, Some(0x20000508), Some(1026));
    f.submit(12);
    f.response(4, 1020, 0, vec![], 1);
    assert!(f.owner.unresolved());
    f.advance();
    f.result(1, Some(0), Some(0));
    assert!(!f.owner.unresolved());
    assert!(f.owner.can_release());
    assert_eq!(f.bus.writes.len(), 3);
}

#[test]
fn interactive_stop_distinguishes_inactive_from_other_errors_and_late_replies() {
    let mut f = Fixture::new(0x10008);
    f.submit(8);
    f.response(1, 1010, 0, vec![], 1);
    f.advance();
    f.result(1, Some(0), Some(0));
    f.owner.observed_active = Some(true);
    for (id, raw, body, inactive) in [
        (2, 0x20000502, vec![], false),
        (3, status::PROTOCOL_STATE_ERROR, vec![0x34], false),
        (4, status::PROTOCOL_STATE_ERROR, vec![], true),
    ] {
        f.submit(12);
        f.response(id - 1, 1020, status::PROTOCOL_STATE_ERROR, vec![], 1);
        assert!(f.owner.unresolved() && !f.owner.can_release());
        f.response(id, 1020, raw, body, 1);
        f.advance();
        f.result(
            1,
            Some(raw),
            status::htc_error_from_calibration_response(1020, raw).unwrap(),
        );
        assert_eq!(f.owner.observed_active, Some(!inactive));
        assert_eq!(f.owner.unresolved(), !inactive);
        assert_eq!(f.owner.can_release(), inactive);
        assert_eq!(f.bus.writes.len(), id as usize);
    }
    f.submit(8);
    f.response(5, 1010, 0, vec![], 1);
    f.advance();
    f.result(1, Some(0), Some(0));
    f.submit(12);
    f.now += 2.;
    f.response(6, 1020, status::PROTOCOL_STATE_ERROR, vec![], 1);
    f.advance();
    f.result(3, None, None);
    assert!(f.owner.unresolved() && !f.owner.can_release());
}

#[test]
fn deadline_does_not_retry_or_apply_late_completion_and_query_does_not_reconcile() {
    let mut f = Fixture::new(0x10008);
    f.submit(8);
    f.now = 2.;
    f.response(1, 1010, 0, vec![], 1);
    f.advance();
    f.result(3, None, None);
    assert!(!f.owner.can_release() && f.owner.unresolved());
    f.response(1, 1010, 0, vec![], 1);
    f.advance();
    assert!(f.owner.take_result().is_none());
    f.submit(14);
    f.response(2, 1490, 0, vec![], 1);
    f.advance();
    f.result(8, None, None); // The diagnostic response omitted calibration state.
    assert_eq!(f.owner.session.state(), State::Uncertain);
    f.submit(13); // Explicit attestation that the device is idle, without a USB command.
    f.result(5, None, None);
    assert!(!f.owner.unresolved() && f.owner.can_release());
    assert_eq!(f.bus.writes.len(), 2);
}

#[test]
fn local_errors_do_not_consume_usb_ids_and_unknown_mutations_block_reconnect() {
    let mut f = Fixture::new(0x10003);
    assert_eq!(f.owner.submit(7, [f32::NAN; 3]), Err(1));
    f.submit(7);
    f.result(2, None, Some(1018)); // unsupported protocol for the IPD command
    f.submit(10);
    f.result(2, None, None); // inactive calibration, rejected before negotiation
    assert!(f.owner.can_release());
    assert!(f.bus.writes.is_empty());
    f.owner.submit(8, [0.; 3]).unwrap();
    assert!(!f.owner.retire(&mut f.broker));
    assert!(f.bus.writes.is_empty());
    f.bus.short = true;
    f.owner.submit(8, [0.; 3]).unwrap();
    assert!(f
        .owner
        .advance(&mut f.bus, &mut f.broker, Mode::Service, 3., 4.)
        .is_err());
    assert!(f.bus.closed && f.owner.unresolved() && f.owner.retire(&mut f.broker));
    assert_eq!(f.bus.writes.len(), 1);
}

#[test]
fn malformed_write_ack_marks_uncertain_and_stale_clock_query_cannot_release_an_active_device() {
    let mut f = Fixture::new(0x10008);
    f.submit(8);
    f.response(1, 1010, 0, vec![0xff], 1);
    f.advance();
    f.result(3, None, None);
    assert!(f.owner.unresolved());
    f.owner.submit(13, [1., 0., 0.]).unwrap();
    f.advance();
    f.result(5, None, None);
    f.submit(14);
    f.now = 3.;
    f.advance();
    f.result(2, None, None);
    assert!(!f.owner.can_release() && f.owner.unresolved());
}
