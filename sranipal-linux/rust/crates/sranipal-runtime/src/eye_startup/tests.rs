mod frequency_cases;
mod profile_cases;
mod stereo;

use super::*;
use sranipal_core::wire::Message;
use sranipal_usb::Kind;
use std::{cell::RefCell, rc::Rc};

const NS: u64 = 1_000_000_000;
const CH: u32 = 3;

#[derive(Default)]
struct Bus {
    input: Option<Vec<u8>>,
    writes: Vec<(Message, f64)>,
    reads: Vec<f64>,
    closes: u32,
    short: bool,
    lost: bool,
}

#[derive(Default, Clone)]
struct Transport(Rc<RefCell<Bus>>);

impl SessionTransport for Transport {
    fn write_bulk(&mut self, bytes: &[u8], deadline: f64) -> sranipal_usb::Result<usize> {
        assert_eq!(&bytes[..4], &CH.to_le_bytes());
        assert_eq!(&bytes[4..8], &((bytes.len() - 8) as u32).to_le_bytes());
        let mut bus = self.0.borrow_mut();
        bus.writes
            .push((Message::decode(&bytes[8..]).unwrap(), deadline));
        Ok(bytes.len() - usize::from(bus.short))
    }
    fn read_bulk(&mut self, deadline: f64) -> sranipal_usb::Result<Option<Vec<u8>>> {
        let mut bus = self.0.borrow_mut();
        bus.reads.push(deadline);
        if bus.lost {
            return Err(UsbError {
                kind: Kind::Disconnected,
                errno: libc::ENODEV,
            });
        }
        Ok(bus.input.take())
    }
    fn close_channel(&mut self, _: u32, _: f64) -> sranipal_usb::Result<()> {
        panic!("startup has no acknowledged channel-close request")
    }
    fn close(&mut self) {
        self.0.borrow_mut().closes += 1;
    }
}

fn config() -> StartupConfig {
    StartupConfig {
        expected_serial: Some("unit".to_string()),
        discover_streams: true,
        wearable_fields: vec![1, 2, 26],
        request_timeout: 2.,
        deadline_ns: 9 * NS,
    }
}
pub(crate) fn scalar(x: u32) -> Vec<u8> {
    let mut data = vec![2, 0, 0, 0, 4];
    data.extend(x.to_be_bytes());
    data
}
pub(crate) fn text(value: &[u8]) -> Vec<u8> {
    let n = value.len() as u32;
    let mut data = vec![20];
    data.extend((4 + n).to_be_bytes());
    data.extend(n.to_be_bytes());
    data.extend(value);
    data
}
fn inner(kind: u32, id: u32, opcode: u32, status: u32, body: Vec<u8>) -> Vec<u8> {
    Message {
        words: [kind, id, 0, opcode, status],
        payload: body,
    }
    .encode()
    .unwrap()
}
fn wrap(raw: &[u8]) -> Vec<u8> {
    let mut bytes = (1u32 << CH).to_le_bytes().to_vec();
    bytes.extend(((raw.len() + 8) as u32).to_le_bytes());
    bytes.extend(raw);
    bytes
}
pub(crate) fn reply(id: u32, opcode: u32, payload: Vec<u8>) -> Vec<u8> {
    wrap(&inner(0x52, id, opcode, 0, payload))
}
pub(crate) fn rates(pairs: &[(u32, u32)]) -> Vec<u8> {
    let mut desc = scalar((((pairs.len() + 1) as u32) << 16) | 0x100);
    desc[0] = 5;
    let mut body = [desc, scalar(99)].concat();
    for (mode, hz) in pairs {
        let mut desc = scalar(0x22af8);
        desc[0] = 5;
        body.extend([desc, scalar(*mode), scalar(*hz)].concat());
    }
    body
}
pub(crate) fn properties() -> Vec<u8> {
    let mut desc = scalar(0x22710);
    desc[0] = 5;
    [desc, scalar(0), text(b"vr")].concat()
}
fn start(transport: &Transport) -> WearableStartup<Transport> {
    WearableStartup::start(
        transport.clone(),
        Broker::new(1).unwrap(),
        Framer::new(Mode::Platform(CH)).unwrap(),
        config(),
        NS,
    )
    .unwrap()
}
fn poll(
    owner: &mut WearableStartup<Transport>,
    transport: &Transport,
    data: Vec<u8>,
) -> Result<StartupTurn, StartupError> {
    transport.0.borrow_mut().input = Some(data);
    owner.poll(&mut || Ok(NS), 3 * NS)
}

#[test]
fn established_broker_and_partial_usb_survive_startup_and_final_ack() {
    let transport = Transport::default();
    let mut broker = Broker::new(1).unwrap();
    broker.commit(1, 1010, 0., 1.).unwrap();
    broker.accept(1, 1010, 0.).unwrap();
    let mut framer = Framer::new(Mode::Platform(CH)).unwrap();
    let first = reply(2, PROTOCOL, scalar(65544));
    assert!(framer.feed(&first[..5]).unwrap().is_empty());
    let mut owner =
        WearableStartup::start(transport.clone(), broker, framer, config(), NS).unwrap();
    assert_eq!(owner.next_request(), Some((2, PROTOCOL)));
    // A preemptive reply for a request sent during this read must be ignored.
    let stale = reply(3, ACCESS_STATE, vec![]);
    poll(&mut owner, &transport, [&first[5..], &stale].concat()).unwrap();
    assert_eq!(owner.protocol_version(), Some(65544));
    assert_eq!(owner.next_request(), Some((3, ACCESS_STATE)));
    let unit = [text(b"unit"), text(b"model"), text(b"line"), text(b"fw")].concat();
    let mut desc = scalar(0x10100);
    desc[0] = 5;
    for (id, opcode, data, next) in [
        (
            3,
            ACCESS_STATE,
            [scalar(1), scalar(88), scalar(1)].concat(),
            1420,
        ),
        (4, 1420, unit, 1330),
        (5, 1330, properties(), 1490),
        (6, 1490, vec![], 1200),
        (7, 1200, [desc, scalar(0)].concat(), SUBSCRIBE),
    ] {
        let notification = wrap(&inner(0x4e, id, 3020, 0, vec![]));
        let turn = poll(
            &mut owner,
            &transport,
            [notification.clone(), reply(id, opcode, data), notification].concat(),
        )
        .unwrap();
        assert_eq!(turn.response_event_index, Some(1));
        assert_eq!(turn.startup_events.len(), 2);
        assert_eq!(turn.metadata.is_some(), opcode != ACCESS_STATE);
        assert_eq!(owner.next_request(), Some((id + 1, next)));
        assert!(turn.streaming_events.is_empty());
    }
    assert_eq!(owner.access_state(), Some([1, 88, 1]));
    let stream = |n| wrap(&inner(0x53, n, WEARABLE, 0, vec![]));
    let last = stream(12);
    let turn = poll(
        &mut owner,
        &transport,
        [
            stream(10),
            reply(8, SUBSCRIBE, vec![]),
            stream(11),
            last[..18].to_vec(),
        ]
        .concat(),
    )
    .unwrap();
    assert!(turn.established);
    assert_eq!(turn.startup_events[0].message.words[1], 10);
    assert_eq!(turn.streaming_events[0].message.words[1], 11);
    assert_eq!(owner.next_request(), None);
    let mut ready = owner.into_established().unwrap();
    assert_eq!(ready.broker.info(), (0, 9, 0));
    assert_eq!(
        ready.framer.feed(&last[18..]).unwrap()[0].message.words[1],
        12
    );
    assert_eq!(ready.streams, [WEARABLE]);
    let bus = transport.0.borrow();
    let sent: Vec<_> = bus
        .writes
        .iter()
        .map(|(m, _)| (m.words[1], m.words[3]))
        .collect();
    assert_eq!(
        sent,
        [
            (2, 1000),
            (3, 1600),
            (4, 1420),
            (5, 1330),
            (6, 1490),
            (7, 1200),
            (8, 1220)
        ]
    );
    let args: Vec<u8> = [WEARABLE, 3, 1, 2, 26]
        .into_iter()
        .flat_map(u32::to_le_bytes)
        .collect();
    assert_eq!(
        bus.writes.last().unwrap().0.payload,
        control::command_payload(1220, &args).unwrap()
    );
    assert_eq!(bus.closes, 0);
}

#[test]
fn access_required_and_refusal_are_terminal_without_further_usb_writes() {
    let transport = Transport::default();
    let mut owner = start(&transport);
    poll(&mut owner, &transport, reply(1, 1000, scalar(65544))).unwrap();
    let body = [scalar(1), scalar(123), scalar(0)].concat();
    assert!(matches!(
        poll(&mut owner, &transport, reply(2, 1600, body)),
        Err(StartupError::AccessRequired { feature_id: 123 })
    ));
    assert_eq!(owner.access_state(), Some([1, 123, 0]));
    assert!(owner.into_established().is_err());
    assert_eq!(transport.0.borrow().writes.len(), 2);
    assert_eq!(transport.0.borrow().closes, 1);
    let transport = Transport::default();
    let mut owner = start(&transport);
    let rejection = wrap(&inner(0x52, 1, PROTOCOL, 29, vec![]));
    assert!(matches!(
        poll(&mut owner, &transport, rejection),
        Err(StartupError::Rejected {
            opcode: PROTOCOL,
            status: 29,
            ..
        })
    ));
    assert!(owner.next_request().is_none());
    assert_eq!(transport.0.borrow().writes.len(), 1);
    assert_eq!(transport.0.borrow().closes, 1);
}

#[test]
fn both_deadlines_bound_reads_and_expire_even_if_a_reply_arrives() {
    for (deadline, limit, overall) in [(9 * NS, 3 * NS, false), (2 * NS, 2 * NS, true)] {
        let transport = Transport::default();
        let c = StartupConfig {
            deadline_ns: deadline,
            ..config()
        };
        let mut owner = WearableStartup::start(
            transport.clone(),
            Broker::new(1).unwrap(),
            Framer::new(Mode::Platform(CH)).unwrap(),
            c,
            NS,
        )
        .unwrap();
        assert!(!owner.poll(&mut || Ok(NS), NS).unwrap().established);
        assert!(transport.0.borrow().reads.is_empty());
        transport.0.borrow_mut().input = Some(reply(1, PROTOCOL, scalar(65544)));
        let mut clocks = [NS, limit].into_iter();
        let failure = owner
            .poll(&mut || Ok(clocks.next().unwrap()), 15 * NS)
            .unwrap_err();
        if overall {
            assert!(matches!(failure, StartupError::Deadline));
        } else {
            assert!(matches!(
                failure,
                StartupError::Timeout {
                    identity: 1,
                    opcode: PROTOCOL
                }
            ));
        }
        assert_eq!(transport.0.borrow().reads, [seconds(limit)]);
        assert_eq!(transport.0.borrow().writes[0].1, seconds(limit));
        assert_eq!(transport.0.borrow().closes, 1);
    }
}

#[test]
fn a_wearable_stream_is_handed_over_only_on_an_empty_successful_ack() {
    for (status, payload) in [(0x20000505, vec![]), (0, vec![5])] {
        let transport = Transport::default();
        let c = StartupConfig {
            discover_streams: false,
            wearable_fields: vec![],
            ..config()
        };
        let mut owner = WearableStartup::start(
            transport.clone(),
            Broker::new(1).unwrap(),
            Framer::new(Mode::Platform(CH)).unwrap(),
            c,
            NS,
        )
        .unwrap();
        let unit = [text(b"unit"), text(b""), text(b""), text(b"")].concat();
        for (i, (op, data)) in [
            (1000, scalar(65544)),
            (1600, [scalar(0), scalar(99), scalar(0)].concat()),
            (1420, unit),
            (1330, properties()),
            (1490, vec![]),
        ]
        .into_iter()
        .enumerate()
        {
            poll(&mut owner, &transport, reply(i as u32 + 1, op, data)).unwrap();
        }
        assert_eq!(owner.next_request(), Some((6, SUBSCRIBE)));
        let denied = wrap(&inner(0x52, 6, SUBSCRIBE, status, payload));
        let data = wrap(&inner(0x53, 10, WEARABLE, 0, vec![]));
        let err = poll(
            &mut owner,
            &transport,
            [data.clone(), denied, data].concat(),
        )
        .unwrap_err();
        if status != 0 {
            assert!(matches!(
                err,
                StartupError::Rejected {
                    identity: 6,
                    opcode: SUBSCRIBE,
                    status: 0x20000505
                }
            ));
        } else {
            assert!(matches!(
                err,
                StartupError::Invalid("unexpected subscription response data")
            ));
        }
        assert!(owner.into_established().is_err());
        let bus = transport.0.borrow();
        assert_eq!(bus.writes.len(), 6);
        assert_eq!(bus.closes, 1);
    }
}

#[test]
fn invalid_config_short_write_disconnect_and_drop_close_once() {
    let transport = Transport::default();
    let c = StartupConfig {
        wearable_fields: vec![1, 1],
        ..config()
    };
    assert!(WearableStartup::start(
        transport.clone(),
        Broker::new(1).unwrap(),
        Framer::new(Mode::Platform(CH)).unwrap(),
        c,
        NS
    )
    .is_err());
    assert!(transport.0.borrow().writes.is_empty());
    assert_eq!(transport.0.borrow().closes, 1);
    let transport = Transport::default();
    let mut owner = start(&transport);
    transport.0.borrow_mut().short = true;
    let error = poll(&mut owner, &transport, reply(1, 1000, scalar(65544))).unwrap_err();
    assert!(matches!(
        error,
        StartupError::Request(RequestError::ShortWrite { .. })
    ));
    drop(owner);
    assert_eq!(transport.0.borrow().writes.len(), 2);
    assert_eq!(transport.0.borrow().closes, 1);
    let transport = Transport::default();
    let mut owner = start(&transport);
    transport.0.borrow_mut().lost = true;
    assert!(matches!(
        owner.poll(&mut || Ok(NS), 2 * NS),
        Err(StartupError::Usb(UsbError {
            kind: Kind::Disconnected,
            ..
        }))
    ));
    assert_eq!(transport.0.borrow().closes, 1);
    let transport = Transport::default();
    drop(start(&transport));
    assert_eq!(transport.0.borrow().closes, 1);
}

#[test]
fn unallocated_subscribe_request_does_not_leave_device_state_uncertain() {
    let (port, mut owner) = profile_cases::prepare_settings(CalibrationPolicy::Off, None);
    let mut broker = Broker::starting_at(1, std::num::NonZeroU32::MAX).unwrap();
    owner.pending = Some(broker.commit(u32::MAX, 1490, 1., 2.).unwrap());
    owner.link.as_mut().unwrap().broker = broker;
    let result = poll(&mut owner, &port, reply(u32::MAX, 1490, vec![]));
    assert!(matches!(
        result,
        Err(StartupError::Request(RequestError::Broker(
            wire::broker::Error::Exhausted
        )))
    ));
    assert!(!owner.subscription_unconfirmed());
    assert_eq!(port.0.borrow().writes.len(), 5);
    assert_eq!(port.0.borrow().closes, 1);
}
