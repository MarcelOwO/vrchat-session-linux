use super::*;
use std::{
    os::unix::fs::symlink,
    path::PathBuf,
    sync::atomic::{AtomicUsize, Ordering},
};

struct Tree(PathBuf);

impl Tree {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let path = std::env::temp_dir().join(format!(
            "sranipal-eye-sysfs-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir(&path).unwrap();
        Self(path)
    }

    fn usb(&self, name: &str, ids: (&str, &str), bus: &str, dev: &str) -> PathBuf {
        let device = self.0.join("devices/pci/usb1").join(name);
        fs::create_dir_all(&device).unwrap();
        for (attr, value) in [
            ("idVendor", ids.0),
            ("idProduct", ids.1),
            ("busnum", bus),
            ("devnum", dev),
        ] {
            fs::write(device.join(attr), value).unwrap();
        }
        let bus_dir = self.0.join("bus/usb/devices");
        fs::create_dir_all(&bus_dir).unwrap();
        symlink(&device, bus_dir.join(name)).unwrap();
        device
    }

    fn hid(&self, name: &str, parent: &Path, uevent: &str, desc: &[u8]) -> PathBuf {
        let device = parent.join(format!("1-2:1.{name}/hid"));
        fs::create_dir_all(&device).unwrap();
        fs::write(device.join("uevent"), uevent).unwrap();
        fs::write(device.join("report_descriptor"), desc).unwrap();
        let entry = self.0.join("class/hidraw").join(name);
        fs::create_dir_all(&entry).unwrap();
        symlink(&device, entry.join("device")).unwrap();
        device
    }
}

impl Drop for Tree {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

const HTC: (&str, &str) = ("0bb4", "0309");
const EYE: (&str, &str) = ("2104", "020f");
const STATUS: &[u8] = &[6, 0, 0xff, 9, 1, 0xa1, 1, 0xc0];
const ID: &str = "DRIVER=hid\nHID_ID=0003:00000BB4:00000309\n";

#[test]
fn usb_symlinks_range_validation_and_reenumeration_follow_current_node() {
    let tree = Tree::new();
    assert!(discover_usb(&tree.0).unwrap().is_empty());
    let mut usb = tree.usb("1-2.4", ("2104\n", "020F"), "001", "8\n");
    tree.usb("1-20.1", EYE, "+0_1", "9_9");
    tree.usb("1-3", HTC, "1", "10");
    tree.usb("usb1", EYE, "1", "11");
    tree.usb("1-2:1.3", EYE, "1", "12");
    symlink(
        "/absent-sranipal-fixture",
        tree.0.join("bus/usb/devices/1-9"),
    )
    .unwrap();
    let found = discover_usb(&tree.0).unwrap();
    assert_eq!(found.len(), 2);
    assert_eq!(found[0].device_node, "/dev/bus/usb/001/008");
    assert_eq!(found[1].device_node, "/dev/bus/usb/001/099");
    assert_eq!(select_usb(&found, None, None), Err(Error::Ambiguous(2)));
    assert_eq!(select_usb(&found, None, Some("1-2")), Ok(0));
    assert_eq!(
        select_usb(&found, Some("1-20.1"), Some("1-2")),
        Err(Error::NotFound)
    );
    assert_eq!(
        select_usb(&found, Some("1-2.4"), Some("1-2.4")),
        Err(Error::NotFound)
    );

    usb.push("devnum");
    for unusable in ["0", "1000", "7_", "not a device number"] {
        fs::write(&usb, unusable).unwrap();
        assert_eq!(discover_usb(&tree.0), Err(Error::Io(libc::EINVAL)));
    }
    fs::remove_file(&usb).unwrap();
    assert_eq!(discover_usb(&tree.0), Err(Error::Io(libc::EINVAL)));
    fs::write(usb, "37").unwrap();
    assert_eq!(
        discover_usb(&tree.0).unwrap()[0].device_node,
        "/dev/bus/usb/001/037"
    );
}

#[test]
fn hid_verifies_nearest_ancestor_and_descriptor_for_each_node() {
    let tree = Tree::new();
    let upstream = tree.usb("1-2", HTC, "1", "2");
    fs::write(upstream.join("product"), "VIVE Pro\n").unwrap();
    let downstream = upstream.join("1-2.3");
    fs::create_dir(&downstream).unwrap();
    fs::write(downstream.join("idVendor"), "2104").unwrap();
    fs::write(downstream.join("idProduct"), "020f").unwrap();

    tree.hid("hidraw7", &downstream, ID, STATUS);
    tree.hid(
        "hidraw1",
        &upstream,
        "HID_ID=wrong\nHID_ID=+0x3:0_bB4:00309\r\n",
        STATUS,
    );
    tree.hid("hidraw2", &upstream, ID, &STATUS[..STATUS.len() - 1]);
    tree.hid("hidraw3", &upstream, ID, &[6, 0, 0xff, 9, 2, 0xa1, 1, 0xc0]);
    tree.hid(
        "hidraw4",
        &upstream,
        "HID_ID=3:bb4:309\nHID_ID=3:bb4:309:4",
        STATUS,
    );
    tree.hid("hidraw-backup", &upstream, ID, STATUS);
    tree.hid("hidraw", &upstream, ID, STATUS);

    let found = discover_hid(&tree.0, false).unwrap();
    assert_eq!(
        found.iter().map(|h| h.node.as_str()).collect::<Vec<_>>(),
        ["/dev/hidraw1", "/dev/hidraw2", "/dev/hidraw3"]
    );
    assert!(found.iter().all(|h| h.usb_topology == "1-2"));
    assert_eq!(
        select_hid(&found, Some("1-2"), None),
        Err(Error::Ambiguous(3))
    );
    assert_eq!(select_hid(&found, Some("1-20"), None), Err(Error::NotFound));
    let status = discover_hid(&tree.0, true).unwrap();
    assert_eq!(status.as_slice(), &found[..1]);
    assert_eq!(select_hid(&status, Some("1-2"), None), Ok(0));

    let control = discover_control_nodes(&tree.0.join("class/hidraw")).unwrap();
    assert_eq!(
        control,
        [
            "/dev/hidraw",
            "/dev/hidraw-backup",
            "/dev/hidraw1",
            "/dev/hidraw2",
            "/dev/hidraw3",
            "/dev/hidraw7"
        ]
    );
    let raw = tree.0.join("class/hidraw/hidraw1/device/report_descriptor");
    fs::write(&raw, vec![0; hid::MAX_DESCRIPTOR + 1]).unwrap();
    assert!(discover_hid(&tree.0, true).unwrap().is_empty());
    fs::remove_file(raw).unwrap();
    assert!(discover_hid(&tree.0, true).unwrap().is_empty());
}

#[test]
fn hubs_and_topology_relationships_use_whole_ports_and_numeric_ancestry() {
    for s in [
        "", "1", "0-1", "01-2", "3-2.0", "1-2.01", "1-", "1-2.", "1-2..3", "1-٢", "1-2:1.0",
    ] {
        assert!(!valid_hub(s), "{s}");
        assert_eq!(select_usb(&[], None, Some(s)), Err(Error::InvalidTopology));
    }
    assert!(valid_hub("12-3.4.999999999999999999999999999"));
    assert_eq!(
        relationship("02-000.4.05", "2-0.4.6"),
        Ok(Some(("2-0.4".into(), 2)))
    );
    assert_eq!(relationship("1-3", "1-3.4.2"), Ok(Some(("1-3".into(), 2))));
    assert_eq!(
        relationship("1-2.4", "1-2.4"),
        Ok(Some(("1-2.4".into(), 0)))
    );
    assert_eq!(relationship("1-2.4", "1-20.4"), Ok(None));
    assert_eq!(relationship("1-2.4", "11-2.4"), Ok(None));
    assert_eq!(relationship("1-2", "11-"), Err(Error::InvalidTopology));
}

#[test]
fn inventory_limit_cannot_yield_a_partial_candidate_list() {
    let tree = Tree::new();
    tree.usb("1-2.5", EYE, "1", "8");
    let dir = tree.0.join("bus/usb/devices");
    for n in 0..MAX_ENTRIES {
        fs::write(dir.join(format!("unused{n}")), []).unwrap();
    }
    assert_eq!(discover_usb(&tree.0), Err(Error::InventoryLimit));
}
