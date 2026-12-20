use sranipal_runtime::Result;
use std::{
    sync::atomic::{AtomicBool, Ordering},
    time::{Duration, Instant},
};
pub(super) static STOP: AtomicBool = AtomicBool::new(false);
extern "C" fn stop(_: libc::c_int) {
    STOP.store(true, Ordering::Relaxed);
}
pub(super) struct Signals {
    old: Vec<(i32, libc::sigaction)>,
}
impl Signals {
    pub(super) fn install() -> Result<Self> {
        let mut result = Self { old: vec![] };
        for sig in [libc::SIGINT, libc::SIGTERM] {
            let mut action: libc::sigaction = unsafe { std::mem::zeroed() };
            action.sa_sigaction = stop as *const () as usize;
            unsafe {
                libc::sigemptyset(&mut action.sa_mask);
            }
            let mut old = std::mem::MaybeUninit::uninit();
            if unsafe { libc::sigaction(sig, &action, old.as_mut_ptr()) } != 0 {
                return Err(std::io::Error::last_os_error().into());
            }
            result.old.push((sig, unsafe { old.assume_init() }));
        }
        Ok(result)
    }
}
impl Drop for Signals {
    fn drop(&mut self) {
        for (sig, old) in &self.old {
            unsafe {
                libc::sigaction(*sig, old, std::ptr::null_mut());
            }
        }
    }
}
pub(super) fn waiting(until: Instant, deadline: Option<Instant>) {
    while !STOP.load(Ordering::Relaxed) {
        let now = Instant::now();
        let until = deadline.map_or(until, |d| d.min(until));
        if now >= until {
            break;
        }
        std::thread::sleep((until - now).min(Duration::from_millis(20)));
    }
}
pub(super) fn stopped(deadline: Option<Instant>) -> bool {
    STOP.load(Ordering::Relaxed) || deadline.is_some_and(|d| Instant::now() >= d)
}
