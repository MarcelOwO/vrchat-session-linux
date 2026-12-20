use super::*;
use std::collections::{BTreeMap, HashMap};
#[derive(Default)]
struct Fs {
    files: HashMap<PathBuf, Vec<u8>>,
    links: BTreeMap<PathBuf, PathBuf>,
    names: Vec<String>,
    denied: Option<PathBuf>,
}
impl Inventory for Fs {
    fn entries(&mut self, _: &Path) -> Result<Vec<String>> {
        Ok(self.names.clone())
    }
    fn is_file(&mut self, p: &Path) -> bool {
        self.files.contains_key(p)
    }
    fn resolve(&mut self, p: &Path) -> Result<PathBuf> {
        self.links.get(p).cloned().ok_or(Error {
            kind: Kind::Io,
            errno: libc::ENOENT,
        })
    }
    fn bytes(&mut self, p: &Path) -> Result<Vec<u8>> {
        if self.denied.as_deref() == Some(p) {
            return Err(Error {
                kind: Kind::Io,
                errno: libc::EACCES,
            });
        }
        self.files.get(p).cloned().ok_or(Error {
            kind: Kind::Io,
            errno: libc::ENOENT,
        })
    }
}
fn add(fs: &mut Fs, n: u32, name: &str, vid: &str, pid: &str) {
    let base = PathBuf::from(format!("/fixture/class/video4linux/video{n}"));
    let usb = PathBuf::from(format!("/fixture/devices/{n}"));
    fs.names.push(format!("video{n}"));
    fs.files
        .insert(base.join("name"), format!("{name}\n").into_bytes());
    fs.files.insert(base.join("index"), b"0\n".to_vec());
    fs.links.insert(base.join("device"), usb.join("interface"));
    fs.files
        .insert(usb.join("idVendor"), vid.as_bytes().to_vec());
    fs.files
        .insert(usb.join("idProduct"), pid.as_bytes().to_vec());
    fs.files
        .insert(usb.join("serial"), vec![0xff, 0, 1, b'\n', b'\n']);
}
fn cameras() -> Vec<Camera> {
    let mut f = Fs::default();
    add(&mut f, 1, "one", "0BB4", "0321");
    add(&mut f, 2, "two", "0bb4", "0321");
    add(&mut f, 3, "USB Camera-OV580", "05a9", "0581");
    discover(&mut f, Path::new("/fixture")).unwrap()
}
#[test]
fn inventory_sorts_lexically_preserves_raw_serial_and_filters() {
    let mut fs = Fs::default();
    add(&mut fs, 2, "other", "1234", "1234");
    add(&mut fs, 10, "preferred", "0BB4", "0321");
    add(&mut fs, 1, "USB Camera-OV580", "05a9", "0581");
    add(&mut fs, 0, "HTC Multimedia Camera", "bad", "?");
    fs.names.extend([
        "video-1".into(),
        "video3gone".into(),
        "video".into(),
        "video99".into(),
    ]);
    let c = discover(&mut fs, Path::new("/fixture")).unwrap();
    assert_eq!(
        c.iter()
            .map(|c| c.candidate.node.as_str())
            .collect::<Vec<_>>(),
        ["/dev/video0", "/dev/video10", "/dev/video1"]
    );
    assert_eq!(c[0].candidate.usb_id, None);
    assert_eq!(c[1].candidate.usb_id.as_deref(), Some("0bb4:0321"));
    assert_eq!(c[1].candidate.serial, Some(vec![0xff, 0, 1]));
    assert_eq!(priority(Some("05a9:0581"), "unknown"), None);
    for name in [
        "HTC Multimedia Camera ",
        "htc multimedia camera",
        "USB Camera-OV580 suffix",
    ] {
        assert_eq!(priority(None, name), None);
    }
}
#[test]
fn required_metadata_permission_failure_is_not_an_absent_camera() {
    let mut fs = Fs::default();
    add(&mut fs, 1, "x", "0bb4", "0321");
    let name = PathBuf::from("/fixture/class/video4linux/video1/name");
    fs.denied = Some(name.clone());
    assert_eq!(
        discover(&mut fs, Path::new("/fixture")).unwrap_err().errno,
        libc::EACCES
    );
    fs.denied = None;
    fs.files.remove(&name);
    assert!(discover(&mut fs, Path::new("/fixture")).unwrap().is_empty());
}

#[test]
fn malformed_and_bounded_metadata_never_relaxes_known_identity() {
    let mut fs = Fs::default();
    add(&mut fs, 1, "x", "0bb4", "0321");
    let index = PathBuf::from("/fixture/class/video4linux/video1/index");
    for text in ["-1", "4294967296"] {
        fs.files.insert(index.clone(), text.as_bytes().to_vec());
        assert_eq!(
            discover(&mut fs, Path::new("/fixture")).unwrap_err().kind,
            Kind::Invalid
        );
    }
    for text in ["x", "", "0x1"] {
        fs.files.insert(index.clone(), text.as_bytes().to_vec());
        assert_eq!(
            discover(&mut fs, Path::new("/fixture")).unwrap()[0]
                .candidate
                .index,
            None
        );
    }
    fs.files.remove(&index);
    assert_eq!(
        discover(&mut fs, Path::new("/fixture")).unwrap()[0]
            .candidate
            .index,
        None
    );
    assert!(discover(&mut fs, Path::new("relative")).is_err());
    fs.names = vec!["video1".into(); MAX_ENTRIES + 1];
    assert!(discover(&mut fs, Path::new("/fixture")).is_err());
}
#[test]
fn rank_ambiguity_and_explicit_selection_never_probe() {
    let c = cameras();
    let no_probe = |_: &Candidate| -> Result<Option<bool>> { panic!("unexpected probe") };
    assert_eq!(
        select(&c, Choice::Preferred, no_probe).unwrap_err().kind,
        Kind::Ambiguous
    );
    assert_eq!(
        select(&c, Choice::Node("/dev/video3"), no_probe).unwrap(),
        2
    );
    assert_eq!(
        select(&c, Choice::Node("/dev/video9"), no_probe)
            .unwrap_err()
            .kind,
        Kind::NotFound
    );
    assert_eq!(
        select(&[], Choice::Preferred, no_probe).unwrap_err().kind,
        Kind::NotFound
    );
}
#[test]
fn auto_rank_and_confirmation_with_exact_probe_order() {
    let c = cameras();
    for (results, confirmed, expected, indices) in [
        ([None, Some(true), Some(true)], false, Ok(1), vec![0, 1]),
        ([None, Some(false), Some(true)], false, Ok(0), vec![0, 1]),
        ([None, Some(false), Some(true)], true, Ok(2), vec![0, 1, 2]),
        (
            [None, Some(false), Some(false)],
            true,
            Err(Kind::Unconfirmed),
            vec![0, 1, 2],
        ),
        (
            [Some(true), Some(true), None],
            false,
            Err(Kind::Ambiguous),
            vec![0, 1],
        ),
        ([Some(false); 3], false, Err(Kind::NotFound), vec![0, 1, 2]),
    ] {
        let mut seen = Vec::new();
        let actual = select(&c, Choice::Auto { confirmed }, |candidate| {
            let i = c.iter().position(|c| c.candidate == *candidate).unwrap();
            seen.push(i);
            Ok(results[i])
        })
        .map_err(|e| e.kind);
        assert_eq!(actual, expected);
        assert_eq!(seen, indices);
    }
}
#[test]
fn gone_and_changed_are_skipped_but_permission_busy_and_other_errors_propagate() {
    let c = cameras();
    for errno in [
        libc::ENOENT,
        libc::ENODEV,
        libc::ENXIO,
        libc::ESHUTDOWN,
        libc::EACCES,
        libc::EBUSY,
        libc::EIO,
    ] {
        let mut calls = 0;
        let result = select(&c, Choice::Auto { confirmed: false }, |_| {
            calls += 1;
            if calls == 1 {
                Err(Error {
                    kind: Kind::Io,
                    errno,
                })
            } else {
                Ok(Some(true))
            }
        });
        if [libc::ENOENT, libc::ENODEV, libc::ENXIO, libc::ESHUTDOWN].contains(&errno) {
            assert_eq!(result.unwrap(), 1);
            assert_eq!(calls, 2);
        } else {
            assert_eq!(result.unwrap_err().errno, errno);
            assert_eq!(calls, 1);
        }
    }
    let mut calls = 0;
    assert_eq!(
        select(&c, Choice::Auto { confirmed: false }, |_| {
            calls += 1;
            if calls == 1 {
                Err(error(Kind::Identity))
            } else {
                Ok(Some(true))
            }
        })
        .unwrap(),
        1
    );
}
#[test]
fn reconnect_restricts_identity_before_probing_renumbered_siblings() {
    let original = cameras()[0].candidate.clone();
    let mut moved = original.clone();
    moved.node = "/dev/video9".into();
    let mut sibling = moved.clone();
    sibling.node = "/dev/video10".into();
    let mut replacement = moved.clone();
    replacement.serial = Some(b"new".to_vec());
    let c = vec![
        Camera {
            candidate: replacement,
            priority: 0,
        },
        Camera {
            candidate: sibling,
            priority: 0,
        },
        Camera {
            candidate: moved,
            priority: 0,
        },
    ];
    let mut seen = Vec::new();
    let i = select(&c, Choice::Reconnect(&original), |candidate| {
        seen.push(candidate.node.clone());
        Ok(Some(candidate.node == "/dev/video9"))
    })
    .unwrap();
    assert_eq!(i, 2);
    assert_eq!(seen, ["/dev/video10", "/dev/video9"]);
    assert_eq!(
        select(&c[..1], Choice::Reconnect(&original), |_| panic!())
            .unwrap_err()
            .kind,
        Kind::Reconnect
    );
    assert_eq!(
        select(&c[2..], Choice::Reconnect(&original), |_| panic!()).unwrap(),
        0
    );
}
#[test]
fn fingerprint_ignores_node_but_retains_identity_fields() {
    let mut c = cameras()[0].candidate.clone();
    let original = camera_id(&c).unwrap();
    c.node = "/dev/video999".into();
    assert_eq!(camera_id(&c).unwrap(), original);
    c.index = None;
    assert_ne!(camera_id(&c).unwrap(), original);
    let mut quoted_text = String::new();
    quoted("a\u{7f}\u{80}\u{1f600}\n\"\\", &mut quoted_text);
    assert_eq!(quoted_text, "\"a\\u007f\\u0080\\ud83d\\ude00\\n\\\"\\\\\"");
}
