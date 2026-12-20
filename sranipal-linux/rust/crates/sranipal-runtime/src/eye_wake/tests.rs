use super::fixture::{install, install_status, Mock, STATUS};
use super::*;
use std::{
    fs,
    path::PathBuf,
    sync::atomic::{AtomicUsize, Ordering},
    thread,
    time::Instant,
};

const OTHER: &[u8] = &[6, 0, 0xff, 9, 2, 0xa1, 1, 0xc0];
const WAIT: Duration = Duration::from_secs(1);

struct Tree(PathBuf);
impl Tree {
    fn new() -> Self {
        static NUMBER: AtomicUsize = AtomicUsize::new(0);
        let path = std::env::temp_dir().join(format!(
            "srl-eye-wake-{}-{}",
            std::process::id(),
            NUMBER.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir(&path).unwrap();
        Self(path)
    }
}
impl Drop for Tree {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn wait_for(mut condition: impl FnMut() -> bool) {
    let until = Instant::now() + Duration::from_secs(2);
    while !condition() {
        assert!(
            Instant::now() < until,
            "HID worker failed to reach the expected state"
        );
        thread::sleep(Duration::from_millis(1));
    }
}

#[test]
fn verifies_the_status_interface_then_sends_only_status_and_challenge_replies() {
    let tree = Tree::new();
    let kernel = install_status(&tree.0, "hidraw27", "2-3.5");
    install(&tree.0, "hidraw4", "2-3.5", OTHER);
    install(&tree.0, "hidraw16", "2-30.5", STATUS);
    let wake = Wake::start(kernel.clone(), &tree.0, Some("2-3"), None, None, WAIT).unwrap();
    assert_eq!(wake.port, "2-3.5");
    assert_eq!(wake.serial, b"vive-hid");
    let mut status = vec![0; 64];
    status[..3].copy_from_slice(&[3, 0xd0, 0x2c]);
    status[61..].copy_from_slice(&[1, 2, 3]);
    kernel
        .0
        .lock()
        .unwrap()
        .readouts
        .extend([vec![0; 8], status]);
    wait_for(|| wake.snapshot().keepalive_responses_sent == 1);
    wake.check().unwrap();
    wake.stop().unwrap();
    let stats = wake.snapshot();
    assert!(stats.joined);
    assert_eq!(
        (
            stats.status_requests_sent,
            stats.valid_status_reports,
            stats.ignored_reports
        ),
        (1, 1, 1)
    );
    assert_eq!(stats.status_codes, BTreeMap::from([(1, 1)]));
    let features = kernel.feature_reports();
    assert_eq!(kernel.closes(), 1);
    let state = kernel.0.lock().unwrap();
    assert_eq!(state.opens, ["/dev/hidraw27"]);
    assert_eq!(state.resolves, [tree.0.join("dev/char/240:27/device")]);
    let mut request = vec![0; 64];
    request[..4].copy_from_slice(&[4, 0x78, 0x29, 0x38]);
    let mut reply = request.clone();
    request[4] = 1;
    request[12] = 1;
    reply[10] = 8;
    reply[47..50].copy_from_slice(&[245, 137, 201]); // CRC32("vive-hid" + 02 03)
    assert_eq!(features, vec![request, reply]);
}

#[test]
fn rebinding_rechecks_fd_port_usage_and_serial_before_any_write() {
    let tree = Tree::new();
    let node = install(&tree.0, "hidraw27", "2-3.5", STATUS);
    let other = install(&tree.0, "hidraw3", "2-3.6", STATUS);
    for fault in [
        "reassigned",
        "usage",
        "serial",
        "ambiguous",
        "absent",
        "permission",
        "gone",
    ] {
        let kernel = Mock::new(if fault == "reassigned" {
            other.clone()
        } else {
            node.clone()
        });
        let mut port = Some("2-3.5");
        let mut serial = Some(b"vive-hid".as_slice());
        match fault {
            "usage" => kernel.0.lock().unwrap().descriptor = OTHER.into(),
            "serial" => serial = Some(b"replacement"),
            "ambiguous" => {
                port = None;
                serial = None;
            }
            "absent" => port = Some("2-3.9"),
            "permission" => kernel.set_open_error(Some(libc::EACCES)),
            "gone" => kernel.set_open_error(Some(libc::ENOENT)),
            _ => (),
        }
        let error = Wake::start(kernel.clone(), &tree.0, Some("2-3"), port, serial, WAIT)
            .err()
            .unwrap();
        assert_eq!(
            error.is_missing_or_open_denied(),
            matches!(fault, "absent" | "permission" | "gone"),
            "{fault}: {error}"
        );
        assert_eq!(error.is_disconnected(), fault == "gone");
        let state = kernel.0.lock().unwrap();
        assert_eq!(
            state.opens.is_empty(),
            matches!(fault, "ambiguous" | "absent")
        );
        assert_eq!(
            state.closes,
            u32::from(matches!(fault, "reassigned" | "usage" | "serial"))
        );
        assert!(state.features.is_empty(), "{fault}");
    }
    // hidraw numbering can change while the physical port and serial remain fixed.
    fs::remove_dir_all(tree.0.join("class/hidraw/hidraw27")).unwrap();
    let new_node = install(&tree.0, "hidraw31", "2-3.5", STATUS);
    let kernel = Mock::new(new_node);
    let wake = Wake::start(
        kernel.clone(),
        &tree.0,
        Some("2-3"),
        Some("2-3.5"),
        Some(b"vive-hid"),
        WAIT,
    )
    .unwrap();
    drop(wake);
    let state = kernel.0.lock().unwrap();
    assert_eq!(state.opens, ["/dev/hidraw31"]);
    assert_eq!((state.features.len(), state.closes), (1, 1));
}

#[test]
fn same_id_products_do_not_wake_unless_both_discovery_and_fd_match() {
    let tree = Tree::new();
    let port = "2-3.5";
    let selected = install(&tree.0, "hidraw27", port, STATUS);
    let other = install(&tree.0, "hidraw28", "2-3.6", STATUS);
    fs::write(other.parent().unwrap().join("product"), "VIVE Pro Eye\n").unwrap();

    // A nonmatching device with identical IDs and usage stays visible in the
    // generic inventory. It neither causes ambiguity nor receives a report.
    let kernel = Mock::new(selected);
    let wake = Wake::start(kernel.clone(), &tree.0, None, None, None, WAIT).unwrap();
    wake.stop().unwrap();
    assert_eq!(kernel.opened_nodes(), ["/dev/hidraw27"]);
    assert_eq!(kernel.feature_reports().len(), 1);
    assert_eq!(discovery::discover_hid(&tree.0, false).unwrap().len(), 2);

    // Simulate hidraw reuse: the fd points to a different USB device with
    // the same apparent port, IDs, status usage and serial as the candidate.
    let replacement = tree.0.join("replacement").join(port);
    let interface = replacement.join("hidraw27");
    fs::create_dir_all(&interface).unwrap();
    fs::write(replacement.join("idVendor"), "0bb4").unwrap();
    fs::write(replacement.join("idProduct"), "0309").unwrap();
    let product = replacement.join("product");
    for value in [
        None,
        Some(b"VIVE Pro ".as_slice()),
        Some(b"VIVE Pro\0"),
        Some(b"vive pro"),
    ] {
        if let Some(value) = value {
            fs::write(&product, value).unwrap();
        }
        let kernel = Mock::new(interface.clone());
        let result = Wake::start(kernel.clone(), &tree.0, None, Some(port), None, WAIT);
        assert!(matches!(result, Err(WakeError::Verify(_))));
        assert_eq!(kernel.opened_nodes(), ["/dev/hidraw27"]);
        assert_eq!((kernel.serial_reads(), kernel.closes()), (0, 1));
        assert!(kernel.feature_reports().is_empty());
    }
}

#[test]
fn startup_write_failure_is_terminal_and_worker_disconnect_or_close_error_is_observable() {
    let tree = Tree::new();
    let node = install(&tree.0, "hidraw22", "2-3.5", STATUS);
    for fault in ["first_write", "unplug", "close"] {
        let kernel = Mock::new(node.clone());
        if fault == "first_write" {
            kernel.0.lock().unwrap().feature_errno = Some(libc::ENODEV);
        }
        let started = Wake::start(kernel.clone(), &tree.0, None, None, None, WAIT);
        if fault == "first_write" {
            let error = started.err().unwrap();
            assert!(!error.is_disconnected() && !error.is_missing_or_open_denied());
        } else {
            let wake = started.unwrap();
            if fault == "unplug" {
                kernel.push_report(vec![]);
                wait_for(|| wake.check().is_err());
            } else {
                kernel.0.lock().unwrap().close_errno = Some(libc::EIO);
            }
            let error = wake.stop().unwrap_err();
            assert_eq!(error.is_disconnected(), fault == "unplug");
            assert!(wake.snapshot().joined);
        }
        let state = kernel.0.lock().unwrap();
        assert_eq!((state.features.len(), state.closes), (1, 1));
    }
}
