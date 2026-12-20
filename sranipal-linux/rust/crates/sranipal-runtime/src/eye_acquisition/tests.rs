use super::*;
use std::{
    ffi::{c_void, CStr},
    fs, io,
    sync::{
        atomic::{AtomicU64, Ordering},
        Arc, Mutex,
    },
};

/// This test kernel cannot open any descriptor, including a real usbfs node.
#[derive(Clone, Default)]
struct Denied(Arc<Mutex<Vec<String>>>);

// SAFETY: open always fails and no method retains pointers or acquires an FD.
unsafe impl Kernel for Denied {
    fn open(&mut self, path: &CStr) -> io::Result<i32> {
        self.0.lock().unwrap().push(path.to_str().unwrap().into());
        Err(io::Error::from_raw_os_error(libc::EACCES))
    }
    fn usb_node(&mut self, _: i32) -> io::Result<bool> {
        unreachable!()
    }
    fn descriptor(&mut self, _: i32) -> io::Result<Vec<u8>> {
        unreachable!()
    }
    unsafe fn ioctl(&mut self, _: i32, _: u64, _: *mut c_void) -> io::Result<i32> {
        unreachable!()
    }
    fn poll(&mut self, _: i32, _: u32) -> io::Result<i16> {
        unreachable!()
    }
    fn now(&self) -> io::Result<f64> {
        unreachable!()
    }
    fn close(&mut self, _: i32) -> io::Result<()> {
        unreachable!()
    }
}

struct Inventory(PathBuf);
impl Inventory {
    fn new() -> Self {
        static SERIAL: AtomicU64 = AtomicU64::new(0);
        let path = std::env::temp_dir().join(format!(
            "srl-eye-acquisition-{}-{}",
            std::process::id(),
            SERIAL.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir(&path).unwrap();
        Self(path)
    }
    fn add(&self, topology: &str, devnum: u32) {
        let device = self.0.join("bus/usb/devices").join(topology);
        fs::create_dir_all(&device).unwrap();
        for (name, value) in [("idVendor", "2104"), ("idProduct", "020f"), ("busnum", "1")] {
            fs::write(device.join(name), value).unwrap();
        }
        fs::write(device.join("devnum"), devnum.to_string()).unwrap();
    }
    fn config(&self) -> AcquisitionConfig {
        AcquisitionConfig {
            sysfs_root: self.0.clone(),
            sysfs_name: None,
            hub: None,
            io_timeout: Duration::from_millis(250),
            startup: StartupConfig {
                expected_serial: None,
                discover_streams: false,
                wearable_fields: vec![],
                request_timeout: 30.,
                deadline_ns: 5_000_000_000,
            },
            calibration: CalibrationPolicy::Off,
            frequency_dir: None,
        }
    }
}
impl Drop for Inventory {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn validate_all_options_before_enumerating_or_claiming() {
    let inventory = Inventory::new();
    inventory.add("1-2.3", 2);
    let device = Denied::default();
    for field in [
        "zero_io",
        "zero_request",
        "nan",
        "duplicate",
        "too_many",
        "serial",
        "bad_hub",
        "foreign_port",
    ] {
        let mut config = inventory.config();
        match field {
            "zero_io" => config.io_timeout = Duration::ZERO,
            "zero_request" => config.startup.request_timeout = 0.,
            "nan" => config.startup.request_timeout = f64::NAN,
            "duplicate" => config.startup.wearable_fields = vec![1, 1],
            "too_many" => config.startup.wearable_fields = (0..257).collect(),
            "serial" => config.startup.expected_serial = Some("".into()),
            "bad_hub" => config.hub = Some("../".into()),
            "foreign_port" => {
                config.hub = Some("1-2".into());
                config.sysfs_name = Some("1-20.3".into());
            }
            _ => unreachable!(),
        }
        let error = acquire(device.clone(), config, &mut || Ok(0), &mut || false)
            .err()
            .unwrap();
        assert_eq!(error.stage, Stage::Config, "{field}");
        assert!(error.selected_topology.is_none());
    }
    assert!(device.0.lock().unwrap().is_empty());
}

#[test]
fn retain_the_selected_port_across_a_renumbered_usbfs_node_and_reject_ambiguous_inventory() {
    let inventory = Inventory::new();
    let device = Denied::default();
    let attempt = |cfg| {
        acquire(device.clone(), cfg, &mut || Ok(0), &mut || false)
            .err()
            .unwrap()
    };
    let missing = attempt(inventory.config());
    assert!(matches!(
        missing.cause,
        Cause::Discovery(discovery::Error::NotFound)
    ));
    inventory.add("1-2.3", 2);
    inventory.add("1-3.3", 3);
    let ambiguous = attempt(inventory.config());
    assert_eq!(ambiguous.stage, Stage::Discovery);
    assert!(matches!(
        ambiguous.cause,
        Cause::Discovery(discovery::Error::Ambiguous(2))
    ));
    assert!(device.0.lock().unwrap().is_empty());
    let mut config = inventory.config();
    config.hub = Some("1-2".into());
    let first = attempt(config);
    assert_eq!(first.stage, Stage::Open);
    assert!(matches!(
        first.cause,
        Cause::Usb(sranipal_usb::Error {
            kind: Kind::Permission,
            errno: libc::EACCES
        })
    ));
    assert!(!first.is_disconnected());
    assert_eq!(first.selected_topology.as_deref(), Some("1-2.3"));

    inventory.add("1-2.3", 27);
    let mut config = inventory.config();
    config.sysfs_name = first.selected_topology;
    assert_eq!(attempt(config).stage, Stage::Open);
    assert_eq!(
        *device.0.lock().unwrap(),
        ["/dev/bus/usb/001/002", "/dev/bus/usb/001/027"]
    );
}

#[test]
fn recheck_time_after_discovery_and_clip_each_io_timeout() {
    let inv = Inventory::new();
    inv.add("1-2.3", 2);
    let device = Denied::default();
    for (moments, stage, topology) in [
        (vec![5_000_000_000], Stage::Config, None),
        (vec![0, 5_000_000_000], Stage::Open, Some("1-2.3")),
    ] {
        let mut ticks = moments.into_iter();
        let failed = acquire(
            device.clone(),
            inv.config(),
            &mut || Ok(ticks.next().unwrap()),
            &mut || false,
        )
        .err()
        .unwrap();
        assert_eq!(failed.stage, stage);
        assert_eq!(failed.selected_topology.as_deref(), topology);
        assert!(matches!(failed.cause, Cause::Deadline));
    }
    assert!(device.0.lock().unwrap().is_empty());
    let mut instants = [1_000_000_000, 1_900_000_000, 2_000_000_000].into_iter();
    let mut clock = || Ok(instants.next().unwrap());
    let mut budget = Timing {
        clock: &mut clock,
        stop: &mut || false,
        overall_ns: 2_000_000_000,
        timeout_ns: 250_000_000,
    };
    assert_eq!(budget.io_deadline(Stage::DeviceInfo).unwrap(), 1.25);
    assert_eq!(budget.io_deadline(Stage::ClockProbe).unwrap(), 2.);
    assert_eq!(
        budget.io_deadline(Stage::Channel).unwrap_err().stage,
        Stage::Channel
    );
}
