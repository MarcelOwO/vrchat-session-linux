use super::usb_io::{data, valid, Response};
use sranipal_core::hid;
use sranipal_hid::{
    sys::System,
    worker::{DeviceTransport, Snapshot, Worker},
    Error,
};
use std::{
    collections::HashMap,
    panic::{catch_unwind, AssertUnwindSafe},
    sync::{Arc, Mutex, OnceLock},
    time::Duration,
};
type NativeWorker = Worker<DeviceTransport<System>>;
#[derive(Default)]
struct Registry {
    last: u64,
    workers: HashMap<u64, Arc<NativeWorker>>,
}
static REGISTRY: OnceLock<Mutex<Registry>> = OnceLock::new();
fn registry() -> &'static Mutex<Registry> {
    REGISTRY.get_or_init(|| Mutex::new(Registry::default()))
}
const SNAPSHOT_BYTES: usize = 2112;
fn encode(s: Snapshot) -> Vec<u8> {
    let mut raw = Vec::with_capacity(SNAPSHOT_BYTES);
    for v in [
        s.state as u32,
        u32::from(s.ready),
        u32::from(s.done),
        u32::from(s.started),
        u32::from(s.joined),
        u32::from(s.stop_requested),
        s.error.map_or(0, |e| e.kind as u32),
        s.error.map_or(0, |e| e.errno as u32),
    ] {
        raw.extend(v.to_le_bytes());
    }
    for v in [s.valid, s.ignored, s.requests, s.responses]
        .into_iter()
        .chain(s.codes)
    {
        raw.extend(v.to_le_bytes());
    }
    raw
}
unsafe fn finish(result: Result<Response, Error>, response: *mut Response) -> i32 {
    match result {
        Ok(value) => {
            response.write(value);
            0
        }
        Err(e) => {
            response.write(Response {
                errno: e.errno,
                ..Default::default()
            });
            e.kind as i32
        }
    }
}
#[no_mangle]
pub extern "C" fn srl_hid_worker_abi_version() -> u32 {
    1
}
/// Creates an idle worker. Owned mode consumes the HID ID; borrowed mode shares
/// its cell. No device I/O, report, or thread is started here.
/// # Safety
/// Serial is length bytes, Response aligned/disjoint; no concurrent mutation.
/// All argument validation precedes ownership transfer. No pointers retained.
#[no_mangle]
pub unsafe extern "C" fn srl_hid_worker_create(
    handle: u64,
    serial: *const u8,
    length: usize,
    request_status: u32,
    own_transport: u32,
    response: *mut Response,
) -> i32 {
    if !(1..=1024).contains(&length)
        || request_status > 1
        || own_transport > 1
        || !valid(serial, length, std::ptr::null_mut(), 0, response)
    {
        return 1;
    }
    let serial = data(serial, length);
    if hid::challenge_crc(serial, &[0, 0]).is_err() {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        let id = {
            let Ok(mut r) = registry().lock() else {
                return 3;
            };
            let Some(id) = r.last.checked_add(1) else {
                return 4;
            };
            r.last = id;
            id
        };
        let transport = match super::hid::worker_transport(handle, own_transport == 1) {
            Ok(t) => t,
            Err(e) => return e,
        };
        // Already validated serial; construction cannot fail after consuming ID.
        let worker = Worker::new(transport, serial, request_status == 1, own_transport == 1)
            .expect("validated serial");
        registry()
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .workers
            .insert(id, Arc::new(worker));
        finish(
            Ok(Response {
                value: id,
                ..Default::default()
            }),
            response,
        )
    }))
    .unwrap_or(3)
}
/// 0 snapshot, 1 start, 2 wait ready, 3 check, 4 stop+join. Timeout seconds for
/// 2/4 is finite 0..86400; zero otherwise. Stop timeout retains handle and fd.
/// # Safety
/// Writable output and aligned disjoint Response; no concurrent buffer access.
/// Snapshot needs 2112 bytes; other ops need zero. Errors leave data intact;
/// errors >=10 update Response with errno and zero other fields.
#[no_mangle]
pub unsafe extern "C" fn srl_hid_worker_call(
    handle: u64,
    action: u32,
    timeout: f64,
    output: *mut u8,
    capacity: usize,
    response: *mut Response,
) -> i32 {
    if action > 4
        || !timeout.is_finite()
        || !(0.0..=86400.0).contains(&timeout)
        || (!matches!(action, 2 | 4) && timeout != 0.0)
        || (action == 0 && capacity < SNAPSHOT_BYTES)
        || !valid(std::ptr::null(), 0, output, capacity, response)
    {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        let worker = {
            let Ok(r) = registry().lock() else {
                return 3;
            };
            let Some(w) = r.workers.get(&handle) else {
                return 5;
            };
            w.clone()
        };
        let result = match action {
            0 => {
                let raw = encode(worker.snapshot());
                std::ptr::copy_nonoverlapping(raw.as_ptr(), output, raw.len());
                Ok(Response {
                    written: raw.len(),
                    ..Default::default()
                })
            }
            1 => worker.start().map(|_| Response::default()),
            2 => worker
                .wait_ready(Duration::from_secs_f64(timeout))
                .map(|_| Response::default()),
            3 => worker.check().map(|_| Response::default()),
            4 => worker
                .stop(Duration::from_secs_f64(timeout))
                .map(|_| Response::default()),
            _ => unreachable!(),
        };
        finish(result, response)
    }))
    .unwrap_or(3)
}
/// Retires the worker ID and requests stop. Does NOT wait for active I/O or
/// imply completion. A detached worker retains its transport until termination.
#[no_mangle]
pub extern "C" fn srl_hid_worker_close(handle: u64) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        let worker = {
            let Ok(mut r) = registry().lock() else {
                return 3;
            };
            r.workers.remove(&handle)
        };
        if let Some(w) = worker {
            w.request_stop();
        }
        0
    }))
    .unwrap_or(3)
}

#[cfg(test)]
mod tests {
    use super::*;
    use sranipal_hid::{worker::State, Kind};
    #[test]
    fn snapshot_encoding_exposes_all_c_fields_and_full_status_range() {
        let mut snapshot = Snapshot {
            state: State::Failed,
            ready: true,
            done: true,
            started: true,
            joined: false,
            stop_requested: true,
            error: Some(Error {
                kind: Kind::Disconnected,
                errno: 19,
            }),
            valid: 123,
            ignored: 4,
            requests: 1,
            responses: 7,
            ..Snapshot::default()
        };
        snapshot.codes[0] = 5;
        snapshot.codes[255] = 118;
        let raw = encode(snapshot);
        assert_eq!(raw.len(), SNAPSHOT_BYTES);
        let word = |offset| u32::from_le_bytes(raw[offset..offset + 4].try_into().unwrap());
        let count = |offset| u64::from_le_bytes(raw[offset..offset + 8].try_into().unwrap());
        assert_eq!(
            (0..8).map(|n| word(n * 4)).collect::<Vec<_>>(),
            vec![2, 1, 1, 1, 0, 1, 17, 19]
        );
        assert_eq!(
            [
                count(32),
                count(40),
                count(48),
                count(56),
                count(64),
                count(2104)
            ],
            [123, 4, 1, 7, 5, 118]
        );
    }
    #[test]
    fn registered_worker_c_calls_validate_then_preserve_lifecycle() {
        // Deliberately no device in this owner: none of these calls can enter
        // the System kernel adapter, including the failed readiness path.
        let worker = Arc::new(
            Worker::new(
                DeviceTransport {
                    device: Arc::new(Mutex::new(None)),
                },
                b"unit-A",
                false,
                true,
            )
            .unwrap(),
        );
        let id = {
            let mut r = registry().lock().unwrap();
            r.last += 1;
            let id = r.last;
            r.workers.insert(id, worker.clone());
            id
        };
        let mut response = Response::default();
        let mut output = [0xa5; SNAPSHOT_BYTES];
        unsafe {
            assert_eq!(
                srl_hid_worker_call(id, 1, 1.0, output.as_mut_ptr(), output.len(), &mut response),
                1
            );
            assert_eq!(
                srl_hid_worker_call(id, 0, 0.0, output.as_mut_ptr(), output.len(), &mut response),
                0
            );
            assert_eq!(response.written, SNAPSHOT_BYTES);
            assert_eq!(output[0], State::New as u8);
            assert_eq!(
                srl_hid_worker_call(id, 1, 0.0, std::ptr::null_mut(), 0, &mut response),
                0
            );
            let end = std::time::Instant::now() + Duration::from_secs(1);
            while !worker.snapshot().done {
                assert!(std::time::Instant::now() < end);
                std::thread::yield_now();
            }
            assert_eq!(
                srl_hid_worker_call(id, 2, 1.0, std::ptr::null_mut(), 0, &mut response),
                Kind::State as i32
            );
            assert_eq!(
                srl_hid_worker_call(id, 4, 1.0, std::ptr::null_mut(), 0, &mut response),
                0
            );
            assert_eq!(
                srl_hid_worker_call(id, 0, 0.0, output.as_mut_ptr(), output.len(), &mut response),
                0
            );
            assert_eq!(output[0], State::Failed as u8);
            assert_eq!(output[8], 1);
            assert_eq!(output[16], 1);
            let saved = output;
            assert_eq!(
                srl_hid_worker_call(id, 3, 0.0, output.as_mut_ptr(), output.len(), &mut response),
                Kind::State as i32
            );
            assert_eq!(output, saved);
            assert_eq!(response.written, 0);
            assert_eq!(srl_hid_worker_close(id), 0);
            assert_eq!(srl_hid_worker_close(id), 0);
            assert_eq!(
                srl_hid_worker_call(id, 0, 0.0, output.as_mut_ptr(), output.len(), &mut response),
                5
            );
        }
    }
}
