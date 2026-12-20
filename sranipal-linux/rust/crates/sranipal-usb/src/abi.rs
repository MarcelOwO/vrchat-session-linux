//! Linux x86-64 usbdevice_fs.h layouts, checked against the installed C headers.
use std::ffi::c_void;
#[repr(C)]
pub struct Control {
    pub typ: u8,
    pub request: u8,
    pub value: u16,
    pub index: u16,
    pub length: u16,
    pub timeout: u32,
    pub data: *mut c_void,
}
#[repr(C)]
pub struct Bulk {
    pub endpoint: u32,
    pub length: u32,
    pub timeout: u32,
    pub data: *mut c_void,
}
#[repr(C)]
#[derive(Default)]
pub struct Urb {
    pub typ: u8,
    pub endpoint: u8,
    pub status: i32,
    pub flags: u32,
    pub buffer: *mut c_void,
    pub buffer_length: i32,
    pub actual_length: i32,
    pub start_frame: i32,
    pub stream_id: u32,
    pub error_count: i32,
    pub signr: u32,
    pub usercontext: *mut c_void,
}
pub const fn ioctl(direction: u64, number: u64, size: usize) -> u64 {
    direction << 30 | (size as u64) << 16 | ('U' as u64) << 8 | number
}
pub const CONTROL: u64 = ioctl(3, 0, std::mem::size_of::<Control>());
pub const BULK: u64 = ioctl(3, 2, std::mem::size_of::<Bulk>());
pub const CLAIM: u64 = ioctl(2, 15, 4);
pub const RELEASE: u64 = ioctl(2, 16, 4);
pub const CONNECTION: u64 = ioctl(2, 32, 24);
pub const SUBMIT: u64 = ioctl(2, 10, std::mem::size_of::<Urb>());
pub const DISCARD: u64 = ioctl(0, 11, 0);
pub const REAP: u64 = ioctl(1, 13, std::mem::size_of::<*mut c_void>());
pub fn layout() -> Vec<u64> {
    use std::mem::{offset_of, size_of};
    vec![
        size_of::<Control>() as u64,
        offset_of!(Control, data) as u64,
        size_of::<Bulk>() as u64,
        size_of::<Urb>() as u64,
        offset_of!(Urb, status) as u64,
        offset_of!(Urb, buffer) as u64,
        offset_of!(Urb, actual_length) as u64,
        offset_of!(Urb, usercontext) as u64,
        CONTROL,
        BULK,
        CLAIM,
        RELEASE,
        CONNECTION,
        SUBMIT,
        DISCARD,
        REAP,
    ]
}
