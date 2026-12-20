use std::{
    env,
    ffi::{CStr, CString},
    os::unix::ffi::OsStrExt,
};

extern "C" {
    fn default_eye_user_config_path(path: *mut libc::c_char, capacity: usize) -> libc::c_int;
    fn read_runtime_eye_enabled(path: *const libc::c_char) -> libc::c_int;
}

pub(super) struct DesktopEyeSettings(CString);

impl DesktopEyeSettings {
    pub(super) fn from_environment() -> Self {
        if let Some(path) = env::var_os("SRANIPAL_LINUX_USER_CONFIG") {
            // Unix environment strings cannot contain interior NULs. An explicit
            // empty path must retain its meaning (unavailable settings).
            return Self(CString::new(path.as_bytes()).expect("invalid environment path"));
        }
        let mut path = [0; libc::PATH_MAX as usize];
        // On success the C path resolver fills this bounded buffer with a C string.
        if unsafe { default_eye_user_config_path(path.as_mut_ptr(), path.len()) } != 0 {
            Self(unsafe { CStr::from_ptr(path.as_ptr()) }.to_owned())
        } else {
            Self(CString::default())
        }
    }

    pub(super) fn enabled(&self) -> bool {
        unsafe { read_runtime_eye_enabled(self.0.as_ptr()) != 0 }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::sdk_host::tests::Directory;
    use std::fs;

    #[test]
    fn shared_reader_handles_absent_acceptance_and_windows_integer_rules() {
        let dir = Directory::new();
        let path = dir.0.join("settings.ini");
        let settings = DesktopEyeSettings(CString::new(path.as_os_str().as_bytes()).unwrap());
        assert!(!settings.enabled());
        for (keys, expected) in [
            ("AcceptEULA=1", false),
            ("EnableEyeTracking=2", false),
            ("EnableEyeTracking=-1", true),
            ("EnableEyeTracking=3suffix", true),
            ("EnableEyeTracking=0x100000002", false),
            ("EnableEyeTracking=0\nEnableEyeTracking=1", false),
            ("EnableEyeTracking=3\nEnableEyeTracking=0", true),
            ("EnableEyeTracking=000000000000000000000000000003", false),
        ] {
            fs::write(&path, format!("[UserConfig]\n{keys}\n")).unwrap();
            assert_eq!(settings.enabled(), expected, "{keys}");
        }
    }
}
