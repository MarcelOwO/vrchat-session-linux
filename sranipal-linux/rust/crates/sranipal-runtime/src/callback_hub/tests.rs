use super::*;
use std::{
    io::{Read, Write},
    os::{fd::AsFd, unix::net::UnixStream},
    sync::mpsc,
    thread,
};

fn publish_camera(hub: &CallbackHub, sequence: u32) {
    hub.publish(&[&[], &sequence.to_le_bytes(), &0u32.to_le_bytes(), &[0; 200]])
        .unwrap();
}

fn event(reader: &mut Reader<'_>) -> (u64, Packet) {
    match reader.read() {
        Event::Frame(epoch, packet) => (epoch, packet),
        _ => panic!("expected a queued frame"),
    }
}

fn sequence(packet: &[u8]) -> u32 {
    u32::from_le_bytes(packet[20008..20012].try_into().unwrap())
}

fn pair() -> (UnixStream, UnixStream) {
    let (client, server) = UnixStream::pair().unwrap();
    client
        .set_read_timeout(Some(Duration::from_secs(3)))
        .unwrap();
    (client, server)
}

fn acknowledge(client: &mut UnixStream) {
    client.write_all(&SUB[..3]).unwrap();
    client.write_all(&SUB[3..]).unwrap();
    let mut ack = [0; 8];
    client.read_exact(&mut ack).unwrap();
    assert_eq!(ack, PUB);
}

fn read_camera(client: &mut UnixStream) -> u32 {
    let mut packet = vec![0; 8 + 20208];
    client.read_exact(&mut packet).unwrap();
    assert_eq!(&packet[..8], &20208u64.to_be_bytes());
    sequence(&packet)
}

#[test]
fn six_sdk_wire_layouts_and_malformed_publications() {
    assert!(CallbackHub::new(13).is_err());
    for (kind, sizes) in [
        (9, &[320000, 4, 4][..]),
        (10, &[108, 320000, 4, 4][..]),
        (11, &[20000, 4, 4, 200][..]),
        (12, &[24, 20000, 4, 4][..]),
        (14, &[120, 20000, 4, 4][..]),
        (15, &[240, 320000, 4, 4][..]),
    ] {
        let hub = CallbackHub::new(kind).unwrap();
        let fields: Vec<_> = sizes
            .iter()
            .enumerate()
            .map(|(i, &size)| vec![i as u8 + 1; size])
            .collect();
        let mut spans: Vec<_> = fields.iter().map(Vec::as_slice).collect();
        hub.publish(&spans).unwrap();
        let mut reader = hub.subscribe().unwrap();
        let (_, packet) = event(&mut reader);
        assert_eq!(
            &packet[..8],
            &(sizes.iter().sum::<usize>() as u64).to_be_bytes()
        );
        assert_eq!(packet[8..], fields.concat());
        assert_eq!(
            hub.publish(&spans[1..]).unwrap_err().kind(),
            io::ErrorKind::InvalidInput
        );
        spans[1] = &[];
        assert_eq!(
            hub.publish(&spans).unwrap_err().kind(),
            io::ErrorKind::InvalidInput
        );
        assert_eq!(hub.lock().next, 1);
    }
}

#[test]
fn shared_ring_seeds_latest_skips_exact_overflow_and_flushes_on_invalidate() {
    let hub = CallbackHub::new(11).unwrap();
    for n in 0..3 {
        publish_camera(&hub, n);
    }
    assert_eq!(hub.lock().ring.len(), 1);
    let mut fast = hub.subscribe().unwrap();
    let mut slow = hub.subscribe().unwrap();
    let (_, first) = event(&mut fast);
    let (_, other) = event(&mut slow);
    assert!(Arc::ptr_eq(&first, &other));
    assert_eq!(sequence(&first), 2);
    assert!(first[8..20008].iter().all(|&b| b == 0));
    for n in 3..23 {
        publish_camera(&hub, n);
        assert_eq!(sequence(&event(&mut fast).1), n);
    }
    for n in 7..23 {
        assert_eq!(sequence(&event(&mut slow).1), n);
    }
    publish_camera(&hub, 23);
    let (old_epoch, old) = event(&mut fast);
    assert_eq!(sequence(&old), 23);
    hub.invalidate();
    publish_camera(&hub, 23);
    let (new_epoch, repeated) = event(&mut slow);
    assert_ne!(old_epoch, new_epoch);
    assert_eq!(old, repeated);
    assert!(Arc::ptr_eq(&repeated, &event(&mut fast).1));
    hub.retire();
    assert!(matches!(slow.read(), Event::Closed));
    assert!(hub.subscribe().is_none());
    assert_eq!(
        hub.publish(&[&[], &[0; 4], &[0; 4], &[0; 200]])
            .unwrap_err()
            .kind(),
        io::ErrorKind::BrokenPipe
    );
}

#[test]
fn subscribers_receive_seed_and_repeated_events_without_changing_fd_flags() {
    let hub = CallbackHub::new(11).unwrap();
    publish_camera(&hub, 17);
    let (mut client, server) = pair();
    let flags = unsafe { libc::fcntl(server.as_raw_fd(), libc::F_GETFL) };
    assert!(flags >= 0 && flags & libc::O_NONBLOCK == 0);
    thread::scope(|scope| {
        let worker = scope.spawn(|| hub.serve(server.as_fd()));
        acknowledge(&mut client);
        assert_eq!(read_camera(&mut client), 17);
        for seq in [18, 18, 19] {
            publish_camera(&hub, seq);
        }
        for seq in [18, 18, 19] {
            assert_eq!(read_camera(&mut client), seq);
        }
        drop(client);
        worker.join().unwrap().unwrap();
    });
    assert_eq!(
        unsafe { libc::fcntl(server.as_raw_fd(), libc::F_GETFL) },
        flags
    );
}

#[test]
fn readiness_rechecked_each_frame_and_invalidation_inside_predicate_discards_old_generation() {
    let hub = CallbackHub::new(11).unwrap();
    let (mut client, server) = pair();
    let (tx, rx) = mpsc::channel();
    thread::scope(|scope| {
        let (control, instructions) = mpsc::channel();
        let (checked, done) = mpsc::channel();
        let hub_ref = &hub;
        let worker = scope.spawn(move || {
            hub_ref.serve_if(server.as_fd(), move || {
                tx.send(()).unwrap();
                let (invalidate, ready) = instructions.recv().unwrap();
                if invalidate {
                    hub_ref.invalidate();
                }
                checked.send(()).unwrap();
                ready
            })
        });
        acknowledge(&mut client);
        for (n, invalidate, ready) in [(1, false, false), (2, true, true), (3, false, true)] {
            publish_camera(&hub, n);
            rx.recv_timeout(Duration::from_secs(2)).unwrap();
            control.send((invalidate, ready)).unwrap();
            done.recv_timeout(Duration::from_secs(2)).unwrap();
        }
        assert_eq!(read_camera(&mut client), 3);
        hub.retire();
        worker.join().unwrap().unwrap();
    });
}

fn small_send_buffer(server: &UnixStream) {
    let buffer: libc::c_int = 4096;
    assert_eq!(
        unsafe {
            libc::setsockopt(
                server.as_raw_fd(),
                libc::SOL_SOCKET,
                libc::SO_SNDBUF,
                std::ptr::from_ref(&buffer).cast(),
                size_of_val(&buffer) as libc::socklen_t,
            )
        },
        0
    );
}

#[test]
fn partial_large_frame_is_terminated_on_invalidate_and_other_readers_still_receive_next_frame() {
    let hub = CallbackHub::new(9).unwrap();
    let (mut stalled, server) = pair();
    small_send_buffer(&server);
    thread::scope(|scope| {
        let hub_ref = &hub;
        let worker = scope.spawn(move || hub_ref.serve(server.as_fd()));
        acknowledge(&mut stalled);
        let old = vec![0xaa; 320000];
        hub.publish(&[&old, &[0; 4], &[0; 4]]).unwrap();
        let mut header = [0; 8];
        stalled.read_exact(&mut header).unwrap();
        assert_eq!(header, 320008u64.to_be_bytes());
        hub.invalidate();
        let next = vec![0xbb; 320000];
        hub.publish(&[&next, &[0; 4], &[0; 4]]).unwrap();
        let mut current = hub.subscribe().unwrap();
        let (_, packet) = event(&mut current);
        assert_eq!(packet[8..320008], next);
        worker.join().unwrap().unwrap();
        let mut tail = Vec::new();
        stalled.read_to_end(&mut tail).unwrap();
        assert!(tail.len() < 320008);
        assert!(tail.iter().all(|&b| b == 0xaa));
    });
}

#[test]
fn malformed_handshake_is_rejected_and_retire_interrupts_partial_handshake() {
    let hub = CallbackHub::new(11).unwrap();
    let (mut client, server) = pair();
    client.write_all(b"badhello").unwrap();
    assert_eq!(
        hub.serve(server.as_fd()).unwrap_err().kind(),
        io::ErrorKind::InvalidData
    );
    let (mut client, server) = pair();
    client.write_all(&SUB[..2]).unwrap();
    thread::scope(|scope| {
        let worker = scope.spawn(|| hub.serve(server.as_fd()));
        hub.retire();
        worker.join().unwrap().unwrap();
    });
}

#[test]
fn blocked_writer_times_out_while_another_peer_receives_every_byte() {
    let hub = CallbackHub::new(9).unwrap();
    let (mut slow, server_slow) = pair();
    let (mut fast, server_fast) = pair();
    small_send_buffer(&server_slow);
    small_send_buffer(&server_fast);
    thread::scope(|scope| {
        let (done, finished) = mpsc::channel();
        let hub_ref = &hub;
        scope.spawn(move || {
            let error = hub_ref.serve(server_slow.as_fd()).unwrap_err();
            done.send(error.kind()).unwrap();
        });
        let fast_worker = scope.spawn(move || hub_ref.serve(server_fast.as_fd()));
        acknowledge(&mut slow);
        acknowledge(&mut fast);
        let image: Vec<u8> = (0..320000).map(|i| (i % 127) as u8).collect();
        hub.publish(&[&image, &[0x12; 4], &[0x34; 4]]).unwrap();
        let mut output = vec![0; 320016];
        fast.read_exact(&mut output).unwrap();
        assert_eq!(&output[..8], &320008u64.to_be_bytes());
        assert_eq!(output[8..320008], image);
        assert_eq!(
            output[320008..],
            [0x12, 0x12, 0x12, 0x12, 0x34, 0x34, 0x34, 0x34]
        );
        assert_eq!(
            finished.recv_timeout(Duration::from_secs(3)).unwrap(),
            io::ErrorKind::TimedOut
        );
        hub.retire();
        fast_worker.join().unwrap().unwrap();
    });
}
