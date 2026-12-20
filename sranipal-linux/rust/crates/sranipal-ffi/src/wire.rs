//! Migration interface for pure transport framing and request ownership.
use sranipal_core::wire::{
    self,
    broker::{Acceptance, Broker, Pending},
    Framer, Message, Mode, Packet, MAX_MESSAGE,
};
use std::{
    collections::HashMap,
    panic::{catch_unwind, AssertUnwindSafe},
    sync::{Arc, Mutex, OnceLock},
};
const FRAME_OUTPUT: usize = 3 * MAX_MESSAGE;
const BROKER_OUTPUT: usize = 28 + 4096 * 24;
pub(super) enum State {
    Framer(Framer),
    Broker(Broker),
    UsbStartup(sranipal_core::usb::Startup),
}
#[derive(Default)]
struct Registry {
    last: u64,
    states: HashMap<u64, Arc<Mutex<State>>>,
}
static REGISTRY: OnceLock<Mutex<Registry>> = OnceLock::new();
fn registry() -> &'static Mutex<Registry> {
    REGISTRY.get_or_init(|| Mutex::new(Registry::default()))
}
pub(super) fn lookup(handle: u64) -> Result<Arc<Mutex<State>>, i32> {
    registry()
        .lock()
        .map_err(|_| 3)?
        .states
        .get(&handle)
        .cloned()
        .ok_or(5)
}
fn boundary(f: impl FnOnce() -> Result<(), i32>) -> i32 {
    catch_unwind(AssertUnwindSafe(f)).map_or(3, |r| r.err().unwrap_or(0))
}
fn wire_status(e: wire::Error) -> i32 {
    match e {
        wire::Error::Allocation => 4,
        wire::Error::TruncatedService => 6,
        wire::Error::TruncatedUsb => 7,
        _ => 2,
    }
}
fn broker_status(e: wire::broker::Error) -> i32 {
    match e {
        wire::broker::Error::Capacity => 8,
        wire::broker::Error::Exhausted | wire::broker::Error::Generation => 9,
        _ => 1,
    }
}
fn batch(packets: &[Packet]) -> Vec<u8> {
    let mut out = (packets.len() as u32).to_le_bytes().to_vec();
    for packet in packets {
        out.extend(packet.direction.to_le_bytes());
        for word in packet.message.words {
            out.extend(word.to_le_bytes());
        }
        out.extend((packet.message.payload.len() as u32).to_le_bytes());
        out.extend_from_slice(&packet.message.payload);
    }
    out
}
unsafe fn valid_output(
    output: *mut u8,
    capacity: usize,
    length: *mut usize,
    needed: usize,
) -> bool {
    !output.is_null() && !length.is_null() && length.is_aligned() && capacity >= needed
}
unsafe fn commit(bytes: &[u8], output: *mut u8, length: *mut usize) {
    std::ptr::copy_nonoverlapping(bytes.as_ptr(), output, bytes.len());
    length.write(bytes.len());
}
/// Kinds 1 inner, 2 total-size USB, 3 excludes-prefix USB, 4 platform USB,
/// 5 request broker, 6 USB startup. Option is channel for kind 4, max_pending for kind 5,
/// zero otherwise. Handles belong to this API and are never reused.
/// # Safety
/// Handle is one writable aligned u64, with no concurrent access.
#[no_mangle]
pub unsafe extern "C" fn srl_wire_create(kind: u32, option: u32, handle: *mut u64) -> i32 {
    if handle.is_null() || !handle.is_aligned() {
        return 1;
    }
    boundary(|| {
        let state = match kind {
            1..=4 => {
                let mode = match kind {
                    1 => Mode::Service,
                    2 => Mode::Total,
                    3 => Mode::ExcludesPrefix,
                    _ => Mode::Platform(option),
                };
                if kind != 4 && option != 0 {
                    return Err(1);
                }
                State::Framer(Framer::new(mode).map_err(wire_status)?)
            }
            5 => State::Broker(Broker::new(option as usize).map_err(broker_status)?),
            6 if option == 0 => State::UsbStartup(sranipal_core::usb::Startup::default()),
            _ => return Err(1),
        };
        let mut r = registry().lock().map_err(|_| 3)?;
        let id = r.last.checked_add(1).ok_or(4)?;
        r.states.try_reserve(1).map_err(|_| 4)?;
        r.states.insert(id, Arc::new(Mutex::new(state)));
        r.last = id;
        handle.write(id);
        Ok(())
    })
}
/// Retire this wire handle; a call already holding its state may finish.
#[no_mangle]
pub extern "C" fn srl_wire_close(handle: u64) -> i32 {
    boundary(|| {
        registry()
            .lock()
            .map_err(|_| 3)?
            .states
            .remove(&handle)
            .map(|_| ())
            .ok_or(5)
    })
}
/// Actions 1 feed, 2 reset, 3 finish, 4 buffered-byte count (u64 LE).
/// A feed is <=1MiB; output capacity is >=3MiB for every action. Feed results
/// are a LE u32 count followed by direction, five header words, payload length
/// (all u32 LE), then unprefixed payload bytes for each packet.
/// Malformed feed resets framing state. Insufficient output capacity does not
/// consume input. Finish reports truncation without discarding partial bytes.
/// # Safety
/// Input covers readable input_len bytes (may be null for zero length). Output
/// covers capacity writable bytes; output_len is a separate aligned writable
/// usize, disjoint from input/output. Input/output may alias. No concurrent
/// buffer mutation; no caller pointer is retained.
#[no_mangle]
pub unsafe extern "C" fn srl_wire_framer(
    handle: u64,
    action: u32,
    input: *const u8,
    input_len: usize,
    output: *mut u8,
    capacity: usize,
    output_len: *mut usize,
) -> i32 {
    if input_len > MAX_MESSAGE
        || (input_len > 0 && input.is_null())
        || !valid_output(output, capacity, output_len, FRAME_OUTPUT)
        || !(1..=4).contains(&action)
        || (action != 1 && input_len != 0)
    {
        return 1;
    }
    boundary(|| {
        let owner = lookup(handle)?;
        let mut state = owner.lock().map_err(|_| 3)?;
        let State::Framer(f) = &mut *state else {
            return Err(5);
        };
        let input = if input_len == 0 {
            &[][..]
        } else {
            std::slice::from_raw_parts(input, input_len)
        };
        let bytes = match action {
            1 => batch(&f.feed(input).map_err(wire_status)?),
            2 => {
                f.reset();
                Vec::new()
            }
            3 => {
                f.finish().map_err(wire_status)?;
                Vec::new()
            }
            _ => (f.buffered() as u64).to_le_bytes().to_vec(),
        };
        if bytes.len() > capacity {
            return Err(1);
        }
        commit(&bytes, output, output_len);
        Ok(())
    })
}
/// Stateless operations: 1 decode inner to a one-packet batch; 2 platform OUT
/// fragments (option channel), encoded as LE u32 count then [u32 size, bytes];
/// 3/4 wrap total/excludes-prefix USB (option direction); 5 encode an inner
/// message from five LE u32 header words, LE u32 payload length and payload.
/// Input <=1MiB; output capacity >=3MiB. Same pointer rules as srl_wire_framer.
/// # Safety
/// Caller must supply valid initialized input and writable output storage and
/// a separate aligned output_len. No concurrent mutation; aliasing permitted.
#[no_mangle]
pub unsafe extern "C" fn srl_wire_transform(
    operation: u32,
    option: u32,
    input: *const u8,
    input_len: usize,
    output: *mut u8,
    capacity: usize,
    output_len: *mut usize,
) -> i32 {
    if input_len > MAX_MESSAGE
        || (input_len > 0 && input.is_null())
        || !valid_output(output, capacity, output_len, FRAME_OUTPUT)
    {
        return 1;
    }
    boundary(|| {
        let input = if input_len == 0 {
            &[][..]
        } else {
            std::slice::from_raw_parts(input, input_len)
        };
        let bytes = match operation {
            1 => batch(&[Packet {
                direction: 0,
                message: Message::decode(input).map_err(wire_status)?,
            }]),
            2 => {
                let chunks = wire::platform_writes(input, option).map_err(wire_status)?;
                let mut bytes = (chunks.len() as u32).to_le_bytes().to_vec();
                for chunk in chunks {
                    bytes.extend((chunk.len() as u32).to_le_bytes());
                    bytes.extend(chunk);
                }
                bytes
            }
            3 | 4 => wire::wrap(input, option, operation == 4).map_err(wire_status)?,
            5 => {
                if input.len() < 24 {
                    return Err(1);
                }
                let length = u32::from_le_bytes(input[20..24].try_into().unwrap()) as usize;
                if length != input.len() - 24 {
                    return Err(1);
                }
                let words = std::array::from_fn(|i| {
                    u32::from_le_bytes(input[i * 4..i * 4 + 4].try_into().unwrap())
                });
                Message {
                    words,
                    payload: input[24..].to_vec(),
                }
                .encode()
                .map_err(wire_status)?
            }
            _ => return Err(1),
        };
        if bytes.len() > capacity {
            return Err(1);
        }
        commit(&bytes, output, output_len);
        Ok(())
    })
}
fn broker_batch(b: &Broker, disposition: u32, items: &[Pending]) -> Vec<u8> {
    let (generation, next, count) = b.info();
    let mut out = generation.to_le_bytes().to_vec();
    out.extend(next.to_le_bytes());
    out.extend((count as u32).to_le_bytes());
    out.extend(disposition.to_le_bytes());
    out.extend((items.len() as u32).to_le_bytes());
    for item in items {
        out.extend(item.identity.to_le_bytes());
        out.extend(item.opcode.to_le_bytes());
        out.extend(item.generation.to_le_bytes());
        out.extend(item.deadline.to_le_bytes());
    }
    out
}
/// Broker actions: 1 next identity (no reservation), 2 commit validated request,
/// 3 accept reply, 4 expire, 5 cancel, 6 disconnect, 7 info, 8 matching request (read only). now/timeout are
/// finite host monotonic seconds; commit requires positive finite timeout and
/// finite resulting deadline. Output capacity >=98332 bytes. Each result is
/// LE [u64 generation,u64 next,u32 pending,u32 disposition,u32 record_count]
/// followed by [u32 id,u32 opcode,u64 generation,f64 deadline] records.
/// Accept disposition 0 accepted, 1 unrelated, 2 expired. It consumes matching
/// expired replies, but does not resend or claim device-side cancellation.
/// # Safety
/// Output and separate output_len storage follow srl_wire_framer's rules.
#[no_mangle]
pub unsafe extern "C" fn srl_wire_broker(
    handle: u64,
    action: u32,
    identity: u32,
    opcode: u32,
    now: f64,
    timeout: f64,
    output: *mut u8,
    capacity: usize,
    output_len: *mut usize,
) -> i32 {
    if !valid_output(output, capacity, output_len, BROKER_OUTPUT) {
        return 1;
    }
    boundary(|| {
        let owner = lookup(handle)?;
        let mut state = owner.lock().map_err(|_| 3)?;
        let State::Broker(b) = &mut *state else {
            return Err(5);
        };
        let mut disposition = 0;
        let items = match action {
            1 => {
                b.next_identity().map_err(broker_status)?;
                Vec::new()
            }
            2 => vec![b
                .commit(identity, opcode, now, timeout)
                .map_err(broker_status)?],
            3 => match b.accept(identity, opcode, now).map_err(broker_status)? {
                Acceptance::Accepted(p) => vec![p],
                Acceptance::Expired(p) => {
                    disposition = 2;
                    vec![p]
                }
                Acceptance::Unrelated => {
                    disposition = 1;
                    Vec::new()
                }
            },
            4 => b.expire(now).map_err(broker_status)?,
            5 => b.cancel(identity).into_iter().collect(),
            6 => b.disconnect().map_err(broker_status)?,
            7 => Vec::new(),
            8 => b.matching(identity, opcode).into_iter().collect(),
            _ => return Err(1),
        };
        let bytes = broker_batch(b, disposition, &items);
        commit(&bytes, output, output_len);
        Ok(())
    })
}
