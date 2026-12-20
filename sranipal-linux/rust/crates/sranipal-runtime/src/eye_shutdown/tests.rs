use super::*;
use sranipal_core::wire::Message;
use std::{cell::Cell, collections::VecDeque};

#[derive(Default)]
struct Link {
    reads: VecDeque<sranipal_usb::Result<Vec<u8>>>,
    writes: Vec<(Vec<u8>, f64)>,
    read_deadlines: Vec<f64>,
    channel_closes: Vec<(u32, f64)>,
    closes: usize,
    short: bool,
    fail_write: bool,
    fail_close: bool,
}

fn io_error() -> UsbError {
    UsbError {
        kind: sranipal_usb::Kind::Io,
        errno: libc::EIO,
    }
}
impl ShutdownTransport for Link {
    fn write_bulk(&mut self, bytes: &[u8], deadline: f64) -> sranipal_usb::Result<usize> {
        self.writes.push((bytes.to_vec(), deadline));
        if self.fail_write {
            Err(io_error())
        } else {
            Ok(bytes.len() - usize::from(self.short))
        }
    }
    fn read_bulk(&mut self, deadline: f64) -> sranipal_usb::Result<Option<Vec<u8>>> {
        self.read_deadlines.push(deadline);
        self.reads.pop_front().transpose()
    }
    fn close_channel(&mut self, channel: u32, deadline: f64) -> sranipal_usb::Result<()> {
        self.channel_closes.push((channel, deadline));
        if self.fail_close {
            Err(io_error())
        } else {
            Ok(())
        }
    }
    fn close(&mut self) {
        self.closes += 1;
    }
}

const SECOND: u64 = 1_000_000_000;
const PLATFORM: Mode = Mode::Platform(2);

fn inner(kind: u32, identity: u32, opcode: u32, status: u32, payload: &[u8]) -> Vec<u8> {
    Message {
        words: [kind, identity, 0, opcode, status],
        payload: payload.to_vec(),
    }
    .encode()
    .unwrap()
}
fn reply(identity: u32) -> Vec<u8> {
    inner(0x52, identity, UNSUBSCRIBE, 0, &[])
}
fn envelope(mask: u32, bytes: &[u8]) -> Vec<u8> {
    [
        mask.to_le_bytes().as_slice(),
        &((bytes.len() + 8) as u32).to_le_bytes(),
        bytes,
    ]
    .concat()
}
fn assert_platform_write(write: &(Vec<u8>, f64), id: u32, stream: u32, deadline: f64) {
    // Exact vendor wire form: LE platform channel/length, BE service fields
    // and a UINT32 element behind the two-byte body prefix.
    let (wire, actual_deadline) = write;
    assert_eq!(*actual_deadline, deadline);
    assert_eq!(&wire[..8], &[2, 0, 0, 0, 35, 0, 0, 0]);
    let mut expected = Vec::new();
    for word in [0x51, id, 0, UNSUBSCRIBE, 0, 11] {
        expected.extend(word.to_be_bytes());
    }
    expected.extend([0, 0, 2, 0, 0, 0, 4]);
    expected.extend(stream.to_be_bytes());
    assert_eq!(wire[8..], expected);
}

#[test]
fn existing_ids_fragmented_input_reverse_order_and_one_ack_per_batch() {
    let mut broker = Broker::new(1).unwrap();
    broker.commit(1, 1220, 0., 3.).unwrap();
    broker.accept(1, 1220, 1.).unwrap();
    let mut link = Link::default();
    let mut framer = Framer::new(PLATFORM).unwrap();
    let partial_event = envelope(4, &inner(0x53, 0, 0x505, 0, &[7]));
    assert!(framer.feed(&partial_event[..18]).unwrap().is_empty());
    let mut stop = EyeShutdown::new(
        &mut broker,
        &[0x505, 0x50b, 0x509],
        PLATFORM,
        10.,
        6 * SECOND,
    )
    .unwrap();
    stop.begin(&mut link, 1.).unwrap();
    assert_platform_write(&link.writes[0], 2, 0x509, 6.);
    let stream = [
        &partial_event[18..],
        &envelope(1, &reply(2)), // wrong platform channel
        &envelope(4, &inner(0x4e, 2, UNSUBSCRIBE, 0, &[])),
        &envelope(4, &inner(0x52, 2, 1220, 0, &[])),
        &envelope(4, &reply(1)), // stale identity
        &envelope(4, &reply(2)), // valid
        &envelope(4, &reply(3)), // impossible future ACK in same read
    ]
    .concat();
    link.reads.push_back(Ok(stream));
    let mut now = || Ok(2 * SECOND);
    assert!(!stop
        .poll(&mut link, &mut framer, &mut now, 8 * SECOND)
        .unwrap());
    assert_eq!(stop.remaining(), [0x505, 0x50b]);
    assert_platform_write(&link.writes[1], 3, 0x50b, 6.);
    let third = envelope(4, &reply(3));
    link.reads.push_back(Ok(third[..10].to_vec()));
    link.reads.push_back(Ok(third[10..].to_vec()));
    assert!(!stop
        .poll(&mut link, &mut framer, &mut now, 4 * SECOND)
        .unwrap());
    assert_eq!(stop.remaining(), [0x505, 0x50b]);
    assert!(!stop
        .poll(&mut link, &mut framer, &mut now, 4 * SECOND)
        .unwrap());
    assert_platform_write(&link.writes[2], 4, 0x505, 6.);
    link.reads.push_back(Ok(envelope(4, &reply(4))));
    assert!(stop
        .poll(&mut link, &mut framer, &mut now, 9 * SECOND)
        .unwrap());
    assert!(stop.remaining().is_empty());
    assert!(stop
        .poll(&mut link, &mut framer, &mut now, 9 * SECOND)
        .unwrap());
    stop.abort(&mut link);
    assert_eq!(link.read_deadlines, [6., 4., 4., 6.]);
    assert_eq!(link.channel_closes, [(2, 6.)]);
    assert_eq!(link.closes, 1);
    assert_eq!(broker.info(), (1, 5, 0));
}

#[test]
fn other_input_and_output_envelope_profiles() {
    for (outgoing, incoming) in [
        (Mode::Service, Mode::Service),
        (Mode::ExcludesPrefix, Mode::Total),
        (Mode::Total, Mode::ExcludesPrefix),
    ] {
        let mut broker = Broker::new(1).unwrap();
        let mut link = Link::default();
        let mut framer = Framer::new(incoming).unwrap();
        let mut stop = EyeShutdown::new(&mut broker, &[0x505], outgoing, 0.5, 5 * SECOND).unwrap();
        stop.begin(&mut link, 2.).unwrap();
        let raw = &link.writes[0].0;
        if outgoing != Mode::Service {
            assert_eq!(&raw[..4], &[0; 4]);
            assert_eq!(
                u32::from_le_bytes(raw[4..8].try_into().unwrap()) as usize,
                if outgoing == Mode::Total {
                    raw.len()
                } else {
                    raw.len() - 8
                }
            );
        }
        let response = reply(1);
        let wire = if incoming == Mode::Service {
            response
        } else {
            wire::wrap(&response, 1, incoming == Mode::ExcludesPrefix).unwrap()
        };
        link.reads.push_back(Ok(wire));
        assert!(stop
            .poll(&mut link, &mut framer, &mut || Ok(2 * SECOND), 3 * SECOND)
            .unwrap());
        assert_eq!(link.read_deadlines, [2.5]);
        assert!(link.channel_closes.is_empty());
        assert_eq!(link.closes, 1);
    }
}

#[test]
fn late_read_and_turn_deadlines_are_distinct() {
    for (hard, expired) in [(9., 4.), (3., 3.)] {
        let mut broker = Broker::new(1).unwrap();
        let mut link = Link::default();
        let mut framer = Framer::new(Mode::Service).unwrap();
        let mut stop = EyeShutdown::new(
            &mut broker,
            &[0x505],
            Mode::Service,
            3.,
            (hard * SECOND as f64) as u64,
        )
        .unwrap();
        stop.begin(&mut link, 1.).unwrap();
        assert!(!stop
            .poll(&mut link, &mut framer, &mut || Ok(2 * SECOND), 2 * SECOND)
            .unwrap());
        assert!(link.read_deadlines.is_empty());
        assert!(!stop
            .poll(
                &mut link,
                &mut framer,
                &mut || Ok(2 * SECOND),
                2 * SECOND + 1
            )
            .unwrap());
        link.reads.push_back(Ok(reply(1)));
        let after = (expired * SECOND as f64) as u64;
        let clock = Cell::new(2 * SECOND);
        let error = stop
            .poll(
                &mut link,
                &mut framer,
                &mut || Ok(clock.replace(after)),
                8 * SECOND,
            )
            .unwrap_err();
        if hard == 9. {
            assert!(matches!(
                error,
                ShutdownError::Timeout {
                    identity: 1,
                    stream: 0x505
                }
            ));
        } else {
            assert!(matches!(error, ShutdownError::Deadline));
        }
        assert_eq!(link.read_deadlines.last(), Some(&expired));
        assert_eq!(stop.remaining(), [0x505]);
        assert_eq!(link.writes.len(), 1);
        assert!(link.channel_closes.is_empty());
        assert_eq!(link.closes, 1);
        assert_eq!(broker.info(), (1, 2, 0));
    }
}

#[test]
fn failure_or_short_write_closes_and_never_retries() {
    for short in [true, false] {
        let mut broker = Broker::new(1).unwrap();
        let mut link = Link {
            short,
            fail_write: !short,
            ..Link::default()
        };
        let mut stop =
            EyeShutdown::new(&mut broker, &[0x505, 0x508], PLATFORM, 1., 3 * SECOND).unwrap();
        let error = stop.begin(&mut link, 0.).unwrap_err();
        if short {
            assert!(matches!(error, ShutdownError::ShortWrite { .. }));
        } else {
            assert!(matches!(error, ShutdownError::Usb(_)));
        }
        assert!(stop.begin(&mut link, 1.).is_err());
        assert!(stop
            .poll(
                &mut link,
                &mut Framer::new(PLATFORM).unwrap(),
                &mut || Ok(SECOND),
                2 * SECOND
            )
            .is_err());
        stop.abort(&mut link);
        assert_eq!(link.closes, 1);
        assert_eq!(link.writes.len(), 1);
        assert!(link.channel_closes.is_empty());
        assert_eq!(broker.info(), (1, 2, 0));
    }
}

#[test]
fn rejected_malformed_or_failed_read_never_sends_another_unsubscribe() {
    for (index, bytes) in [
        Ok(envelope(4, &inner(0x52, 1, UNSUBSCRIBE, 0x123, &[]))),
        Ok(envelope(4, &inner(0x52, 1, UNSUBSCRIBE, 0, &[7]))),
        Ok([0; 8].to_vec()),
        Err(io_error()),
    ]
    .into_iter()
    .enumerate()
    {
        let mut broker = Broker::new(1).unwrap();
        let mut link = Link::default();
        let mut stop =
            EyeShutdown::new(&mut broker, &[0x505, 0x509], PLATFORM, 2., 4 * SECOND).unwrap();
        stop.begin(&mut link, 0.).unwrap();
        link.reads.push_back(bytes);
        let error = stop
            .poll(
                &mut link,
                &mut Framer::new(PLATFORM).unwrap(),
                &mut || Ok(SECOND),
                3 * SECOND,
            )
            .unwrap_err();
        match index {
            0 => assert!(matches!(
                error,
                ShutdownError::Rejected {
                    identity: 1,
                    stream: 0x509,
                    status: 0x123
                }
            )),
            1 => assert!(matches!(
                error,
                ShutdownError::UnexpectedPayload {
                    identity: 1,
                    stream: 0x509
                }
            )),
            2 => assert!(matches!(error, ShutdownError::Framing(_))),
            _ => assert!(matches!(error, ShutdownError::Usb(_))),
        }
        assert_eq!(stop.remaining(), [0x505, 0x509]);
        assert_eq!(link.closes, 1);
        assert!(link.channel_closes.is_empty());
        assert_eq!(link.writes.len(), 1);
    }
}

#[test]
fn channel_close_failure_still_releases_device_and_is_terminal() {
    let mut broker = Broker::new(1).unwrap();
    let mut link = Link {
        fail_close: true,
        ..Link::default()
    };
    let mut stop = EyeShutdown::new(&mut broker, &[0x505], PLATFORM, 0.25, 5 * SECOND).unwrap();
    stop.begin(&mut link, 1.).unwrap();
    link.reads.push_back(Ok(envelope(4, &reply(1))));
    let mut framer = Framer::new(PLATFORM).unwrap();
    assert!(matches!(
        stop.poll(&mut link, &mut framer, &mut || Ok(SECOND), 2 * SECOND),
        Err(ShutdownError::Usb(_))
    ));
    assert!(stop.remaining().is_empty());
    assert!(stop
        .poll(&mut link, &mut framer, &mut || Ok(SECOND), 2 * SECOND)
        .is_err());
    stop.abort(&mut link);
    assert_eq!(link.channel_closes, [(2, 1.25)]);
    assert_eq!(link.closes, 1);
}

#[test]
fn invalid_handoff_retains_broker_and_expired_start_performs_no_io_write() {
    let mut broker = Broker::new(1).unwrap();
    broker.commit(1, 1000, 0., 4.).unwrap();
    assert!(EyeShutdown::new(&mut broker, &[0x505], PLATFORM, 1., SECOND).is_err());
    assert_eq!(broker.info(), (0, 2, 1));
    broker.accept(1, 1000, 1.).unwrap();
    for (streams, mode, timeout) in [
        (&[][..], PLATFORM, 1.),
        (&[0x505, 0x505], PLATFORM, 1.),
        (&[0x505, 0x404], PLATFORM, 1.),
        (&[0x505], Mode::Platform(12), 1.),
        (&[0x505], PLATFORM, f64::NAN),
    ] {
        assert!(EyeShutdown::new(&mut broker, streams, mode, timeout, SECOND).is_err());
        assert_eq!(broker.info(), (0, 2, 0));
    }
    let mut link = Link::default();
    let mut stop = EyeShutdown::new(&mut broker, &[0x505], PLATFORM, 1., SECOND).unwrap();
    assert!(matches!(
        stop.begin(&mut link, 1.),
        Err(ShutdownError::Deadline)
    ));
    assert_eq!(link.closes, 1);
    assert!(link.writes.is_empty());
    assert_eq!(broker.info(), (1, 2, 0));
}

#[test]
fn last_request_identity_completes_a_single_subscription() {
    let mut broker = Broker::starting_at(1, std::num::NonZeroU32::MAX).unwrap();
    let mut link = Link::default();
    let mut framer = Framer::new(PLATFORM).unwrap();
    let mut stop = EyeShutdown::new(&mut broker, &[0x505], PLATFORM, 1., 3 * SECOND).unwrap();
    stop.begin(&mut link, 1.).unwrap();
    assert_platform_write(&link.writes[0], u32::MAX, 0x505, 2.);
    link.reads.push_back(Ok(envelope(4, &reply(u32::MAX))));
    assert!(stop
        .poll(&mut link, &mut framer, &mut || Ok(SECOND), 2 * SECOND)
        .unwrap());
    assert!(stop.remaining().is_empty());
    assert_eq!(link.writes.len(), 1);
    assert_eq!(link.channel_closes, [(2, 2.)]);
    assert_eq!(link.closes, 1);
    assert_eq!(broker.next_identity(), Err(broker::Error::Exhausted));
}

#[test]
fn two_subscriptions_with_only_one_request_identity_preserve_the_broker() {
    let mut broker = Broker::starting_at(1, std::num::NonZeroU32::MAX).unwrap();
    let original = broker.info();
    assert!(matches!(
        EyeShutdown::new(&mut broker, &[0x505, 0x50b], PLATFORM, 1., SECOND),
        Err(ShutdownError::Broker(broker::Error::Exhausted))
    ));
    assert_eq!(broker.info(), original);
    assert_eq!(broker.next_identity(), Ok(u32::MAX));
}
