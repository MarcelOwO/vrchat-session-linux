use super::*;
use std::{
    ffi::OsString,
    fs::{self, Permissions},
    io::ErrorKind,
    os::unix::{
        ffi::OsStringExt,
        fs::{DirBuilderExt, PermissionsExt},
    },
    ptr,
};

#[test]
fn rejects_invalid_arguments_and_keeps_output_unchanged() {
    assert_eq!(srl_master_announcement_abi_version(), 1);
    let mut result = 0xaabbccdd_u64;
    let out = ptr::addr_of_mut!(result);
    let bytes = b"/path\0tail";
    unsafe {
        assert_eq!(
            srl_master_announcement_open(ptr::null(), 10, 1, 10, 11, out),
            1
        );
        assert_eq!(
            srl_master_announcement_open(bytes.as_ptr(), 0, 1, 10, 11, out),
            1
        );
        assert_eq!(
            srl_master_announcement_open(bytes.as_ptr(), bytes.len(), 1, 10, 11, out),
            1
        );
        assert_eq!(
            srl_master_announcement_open(bytes.as_ptr(), 1, 3, 10, 11, out),
            1
        );
        assert_eq!(
            srl_master_announcement_open(bytes.as_ptr(), 1, 1, 10, 11, ptr::null_mut()),
            1
        );
        assert_eq!(
            srl_master_announcement_open(out.cast(), 8, 1, 10, 11, out),
            1
        );
        assert_eq!(
            srl_master_announcement_open(bytes.as_ptr(), 1, 1, 10, 10, out),
            1
        );
        assert_eq!(
            srl_master_announcement_open(bytes.as_ptr(), 1, 1, 0, 10, out),
            1
        );
    }
    assert_eq!(result, 0xaabbccdd_u64);
}

#[test]
fn publishes_in_non_utf8_directory_and_returns_permission_errno() {
    let mut name = format!("srl-ffi-ports-{}-", std::process::id()).into_bytes();
    name.push(0xf7);
    let directory = std::env::temp_dir().join(OsString::from_vec(name));
    fs::DirBuilder::new()
        .mode(0o700)
        .create(&directory)
        .unwrap();
    let path = directory.as_os_str().as_bytes();
    let mut handle = 0;
    assert_eq!(
        unsafe {
            srl_master_announcement_open(path.as_ptr(), path.len(), 1, 0x8001, 0x82ff, &mut handle)
        },
        0
    );
    assert_ne!(handle, 0);
    let record = directory.join("eye.ports");
    let expected = b"SRPORT01\x01\x80\xff\x82";
    assert_eq!(&fs::read(&record).unwrap(), expected);
    fs::set_permissions(&directory, Permissions::from_mode(0o722)).unwrap();
    let mut other = u64::MAX;
    let code =
        unsafe { srl_master_announcement_open(path.as_ptr(), path.len(), 1, 55, 56, &mut other) };
    assert!(code < 0);
    assert_eq!(
        std::io::Error::from_raw_os_error(-code).kind(),
        ErrorKind::PermissionDenied
    );
    assert_eq!(other, u64::MAX);
    assert_eq!(srl_master_announcement_close(handle), 0);
    assert_eq!(srl_master_announcement_close(handle), 0);
    assert_eq!(&fs::read(&record).unwrap(), expected);
    fs::remove_dir_all(directory).unwrap();
}
