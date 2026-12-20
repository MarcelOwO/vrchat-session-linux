//! Offline UVC codecs and deterministic exchange replay. No kernel transport.
use super::usb_io::{data, valid, Response};
use sranipal_core::uvc::{self, Error, PropertyIo};
use std::{
    collections::VecDeque,
    panic::{catch_unwind, AssertUnwindSafe},
};
fn encode_unit(unit: &uvc::Extension, raw: &mut Vec<u8>) {
    for v in [
        unit.configuration,
        unit.interface,
        unit.alternate,
        unit.unit,
    ] {
        raw.extend((v as u32).to_le_bytes());
    }
    raw.extend(unit.guid);
    raw.extend((unit.controls.len() as u32).to_le_bytes());
    raw.extend(&unit.controls);
}
#[no_mangle]
pub extern "C" fn srl_uvc_abi_version() -> u32 {
    1
}
/// Offline Linux ioctl ABI: query number, struct size, size/data offsets.
/// # Safety
/// Output covers exactly four aligned u64 values; no concurrent access.
#[no_mangle]
pub unsafe extern "C" fn srl_uvc_io_layout(output: *mut u64, count: usize) -> i32 {
    if output.is_null() || !output.is_aligned() || count != 4 {
        return 1;
    }
    use sranipal_v4l2::sys::{XuQuery, UVC_QUERY};
    let values = [
        UVC_QUERY,
        std::mem::size_of::<XuQuery>() as u64,
        std::mem::offset_of!(XuQuery, size) as u64,
        std::mem::offset_of!(XuQuery, data) as u64,
    ];
    std::ptr::copy_nonoverlapping(values.as_ptr(), output, 4);
    0
}
/// Pure operations1 extensions,2 select(config low8,interface bits8..15 when
/// bit16 set),3 setup reports,4 release,5 mode,6 switch(input bool byte).
/// For3..6 option=report length. No pointers retained; no I/O.
/// # Safety
/// Input/output cover lengths; aligned Response disjoint. No concurrent buffer
/// mutation. Input/output can alias. Errors leave both outputs unchanged.
#[no_mangle]
pub unsafe extern "C" fn srl_uvc_transform(
    action: u32,
    option: u32,
    input: *const u8,
    length: usize,
    output: *mut u8,
    capacity: usize,
    response: *mut Response,
) -> i32 {
    if length > 1024 * 1024 || !valid(input, length, output, capacity, response) {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        let input = data(input, length);
        let result = (|| -> Result<Vec<u8>, Error> {
            let mut raw = Vec::new();
            match action {
                1 if option == 0 => {
                    let units = uvc::extensions(input)?;
                    raw.extend((units.len() as u32).to_le_bytes());
                    for unit in units {
                        encode_unit(&unit, &mut raw);
                    }
                }
                2 if option & !0x1ffff == 0 => {
                    let units = uvc::extensions(input)?;
                    let unit = uvc::select(
                        &units,
                        option as u8,
                        if option & 0x10000 != 0 {
                            Some((option >> 8) as u8)
                        } else {
                            None
                        },
                    )?;
                    encode_unit(&unit, &mut raw);
                }
                3 if input.is_empty() => {
                    for (address, value) in uvc::SETTINGS {
                        raw.extend(uvc::register_report(option as usize, address, value)?);
                    }
                }
                4 if input.is_empty() => raw = uvc::register_report(option as usize, 0, 0)?,
                5 if input.is_empty() => raw = uvc::mode_report(option as usize)?,
                6 if input.len() == 1 && input[0] <= 1 => {
                    raw = uvc::stream_report(option as usize, input[0] != 0)?
                }
                _ => return Err(Error::Bounds),
            }
            Ok(raw)
        })();
        let raw = match result {
            Ok(r) => r,
            Err(e) => return e as i32,
        };
        if raw.len() > capacity {
            return 1;
        }
        if !raw.is_empty() {
            std::ptr::copy_nonoverlapping(raw.as_ptr(), output, raw.len());
        }
        response.write(Response {
            written: raw.len(),
            ..Default::default()
        });
        0
    }))
    .unwrap_or(3)
}
struct Replay {
    writes: VecDeque<(i32, Vec<u8>)>,
    reads: VecDeque<(i32, Vec<u8>)>,
    waits: u32,
    write_calls: u32,
    read_calls: u32,
    trace: Option<Vec<u8>>,
}
impl PropertyIo for Replay {
    type Failure = Error;
    fn call(&mut self, write: bool, report: &mut [u8]) -> Result<i32, Error> {
        if let Some(trace) = &mut self.trace {
            trace.extend(u32::from(write).to_le_bytes());
            trace.extend_from_slice(report);
        }
        let step = if write {
            self.write_calls += 1;
            self.writes.pop_front()
        } else {
            self.read_calls += 1;
            self.reads.pop_front()
        }
        .ok_or(Error::Report)?;
        report.copy_from_slice(&step.1);
        Ok(step.0)
    }
    fn wait_ms(&mut self) -> Result<(), Error> {
        self.waits += 1;
        Ok(())
    }
}
fn script(raw: &[u8], length: usize) -> VecDeque<(i32, Vec<u8>)> {
    raw.chunks_exact(length + 4)
        .map(|c| {
            (
                i32::from_le_bytes(c[..4].try_into().unwrap()),
                c[4..].to_vec(),
            )
        })
        .collect()
}
/// Script records are signed LE i32 status followed by length updated bytes.
/// Flags lower-retry1,record-input-trace2. Output32-byte metadata, final report,
/// then optional per-operation (u32 write bool, input report). Pure replay only.
/// # Safety
/// Caller buffers cover lengths/counts; aligned disjoint Response. No concurrent
/// mutation. Input/output may alias. Errors leave output and Response intact.
#[no_mangle]
pub unsafe extern "C" fn srl_uvc_replay(
    request: *const u8,
    length: usize,
    writes: *const u8,
    write_count: usize,
    reads: *const u8,
    read_count: usize,
    flags: u32,
    output: *mut u8,
    capacity: usize,
    response: *mut Response,
) -> i32 {
    if !(2..=65536).contains(&length) || write_count > 2048 || read_count > 2048 || flags > 3 {
        return 1;
    }
    let write_bytes = (length + 4) * write_count;
    let read_bytes = (length + 4) * read_count;
    if write_bytes + read_bytes > 32 * 1024 * 1024
        || !valid(request, length, output, capacity, response)
        || !valid(writes, write_bytes, output, capacity, response)
        || !valid(reads, read_bytes, output, capacity, response)
    {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        let mut replay = Replay {
            writes: script(data(writes, write_bytes), length),
            reads: script(data(reads, read_bytes), length),
            waits: 0,
            write_calls: 0,
            read_calls: 0,
            trace: if flags & 2 != 0 {
                Some(Vec::new())
            } else {
                None
            },
        };
        let result = match uvc::exchange(data(request, length), &mut replay, flags & 1 != 0) {
            Ok(r) => r,
            Err(e) => return e as i32,
        };
        let mut raw = Vec::new();
        for value in [
            result.status as u32,
            result.write_status as u32,
            result.writes,
            result.reads,
            result.last_marker as u32,
            replay.waits,
            replay.write_calls,
            replay.read_calls,
        ] {
            raw.extend(value.to_le_bytes());
        }
        raw.extend(result.buffer);
        if let Some(trace) = replay.trace {
            raw.extend(trace);
        }
        if raw.len() > capacity {
            return 1;
        }
        std::ptr::copy_nonoverlapping(raw.as_ptr(), output, raw.len());
        response.write(Response {
            written: raw.len(),
            ..Default::default()
        });
        0
    }))
    .unwrap_or(3)
}
