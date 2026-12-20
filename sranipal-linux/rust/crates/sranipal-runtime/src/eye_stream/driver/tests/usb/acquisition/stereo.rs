//! Scripted usbfs peer for the native eye device, controlled by an external SDK reader.
use super::*;

const GAZE: u32 = 0x505;
const IMAGES: u32 = 0x50b;

fn image_fragments(usb: &mut Usb, path: &Path) {
    if path.is_file() {
        let wire = wrap(&fs::read(path).unwrap(), 1, false).unwrap();
        // Split the outer header, the inner record and the two camera payloads across URBs.
        usb.fragments.push_back(wire[..3].to_vec());
        usb.fragments
            .extend(wire[3..].chunks(8191).map(<[u8]>::to_vec));
    }
}

#[test]
#[ignore = "runs native USB stereo acquisition with external SDK and VRCFaceTracking readers"]
fn stereo_for_external_reader() {
    let root = PathBuf::from(std::env::var_os("SRANIPAL_TEST_ACQUISITION_EXCHANGE").unwrap());
    let sequences: Vec<u32> =
        serde_json::from_slice(&fs::read(root.join("sequences.json")).unwrap()).unwrap();
    let scenario = fs::read_to_string(root.join("scenario")).unwrap();
    let accepted = matches!(scenario.as_str(), "accepted" | "early-pair" | "split-pair");
    let advertised = scenario != "missing";
    assert!(matches!(
        scenario.as_str(),
        "accepted" | "denied" | "missing" | "early-pair" | "split-pair" | "early-denied"
    ));
    let (mut config, mut device) = setup(&root, Fault::None);
    config.eye_image_assets = Some(fs::read_to_string(root.join("assets-path")).unwrap().into());
    handshake_catalogue(&mut device, advertised);
    let mut request_id = 8;
    let mut subscriptions = vec![(1220, GAZE)];
    let mut ack_read = None;
    if advertised {
        queue_request(
            &mut device.usb,
            request_id,
            1220,
            &[IMAGES.to_le_bytes(), 0u32.to_le_bytes()].concat(),
            vec![],
        );
        subscriptions.push((1220, IMAGES));
        if !accepted {
            let rejected = Message {
                words: [0x52, request_id, 0, 1220, 0x20000505],
                payload: vec![],
            };
            *device.usb.fragments.back_mut().unwrap() =
                wrap(&rejected.encode().unwrap(), 1, false).unwrap();
        }
        let ack = device.usb.fragments.pop_back().unwrap();
        let start = device.usb.fragments.len();
        for side in [0, 1] {
            image_fragments(
                &mut device.usb,
                &root.join(format!("before-ack-{side}.image")),
            );
        }
        if start == device.usb.fragments.len() {
            device.usb.fragments.push_back(ack);
        } else {
            // The last early eye image completes before the reply in this read.
            device.usb.fragments.back_mut().unwrap().extend(ack);
        }
        ack_read = Some(device.usb.fragments.len() - 1);
        request_id += 1;
    }
    for index in 0..sequences.len() {
        for side in [0, 1] {
            image_fragments(&mut device.usb, &root.join(format!("{index}-{side}.image")));
        }
        device.usb.fragments.push_back(
            wrap(
                &fs::read(root.join(format!("{index}.usb"))).unwrap(),
                1,
                false,
            )
            .unwrap(),
        );
    }
    if let Some(index) = ack_read {
        // Preserve real wire ordering when the first post-ACK record or its
        // fragmented header starts in the same kernel read as the ACK.
        let post = device.usb.fragments.remove(index + 1).unwrap();
        let ack = &mut device.usb.fragments[index];
        ack.extend(post);
        assert!(ack.len() <= 16_384);
    }
    for stream in [IMAGES, GAZE]
        .into_iter()
        .filter(|&s| s == GAZE || accepted)
    {
        queue_request(
            &mut device.usb,
            request_id,
            1230,
            &stream.to_le_bytes(),
            vec![],
        );
        subscriptions.push((1230, stream));
        request_id += 1;
    }
    device.usb.channel_controls.push_back((0x42, 0));
    let hold = root
        .join("serve-controls-while-held")
        .exists()
        .then(|| Arc::new(std::sync::atomic::AtomicBool::new(false)));
    device.usb.reader_hold.clone_from(&hold);
    let audit = device.audit.clone();
    let receive_time = root
        .join("record-camera-clock")
        .exists()
        .then(|| Arc::new(AtomicU64::new(0)));
    device.usb.receive_time_ns.clone_from(&receive_time);
    let usb_clock = Arc::clone(device.usb.clock_ns.as_ref().unwrap());
    let mut ordinary_clock = checked_clock(&device.usb);
    let mut clock = || {
        let fixed = receive_time
            .as_ref()
            .map_or(0, |t| t.load(Ordering::Relaxed));
        if fixed == 0 {
            return ordinary_clock();
        }
        usb_clock.store(fixed, Ordering::Relaxed);
        Ok(fixed)
    };
    let path = config.frame_dir.join("eye.frame");
    let end = Instant::now() + Duration::from_secs(90);
    let mut index = 0;
    let report = run_generation(config, device, &mut clock, &mut || {
        if index == sequences.len() {
            return true;
        }
        if let Ok(mut frame) = fs::File::open(&path) {
            let mut prefix = [0u8; 32];
            frame.read_exact(&mut prefix).unwrap();
            if u32::from_le_bytes(prefix[28..32].try_into().unwrap()) == sequences[index] {
                if let Some(hold) = &hold {
                    let consumed = root.join(format!("consumed-{index}")).exists();
                    if !hold.swap(!consumed, Ordering::AcqRel) {
                        fs::write(root.join(format!("ready-{index}")), b"").unwrap();
                    }
                    if !consumed {
                        return Instant::now() >= end;
                    }
                } else {
                    wait_for_external_reader(&root, index);
                }
                index += 1;
            }
        }
        index == sequences.len() || Instant::now() >= end
    });
    assert_eq!(index, sequences.len(), "{report:?}");
    assert_eq!(report.outcome, "stopped", "{report:?}");
    assert!(report.shutdown_acknowledged && !path.exists());
    let audit = audit.lock().unwrap();
    assert_eq!(audit.opens, ["/dev/bus/usb/002/019"]);
    assert_eq!(audit.closes, 1);
    assert_eq!(audit.bulk_requests.len(), 6 + subscriptions.len());
    // Every bulk write was compared with its complete expected encoding by
    // Usb::ioctl; include the decoded stream identities alongside the actual IDs.
    let controls: Vec<_> = audit.bulk_requests[6..]
        .iter()
        .zip(subscriptions)
        .map(|(&(id, actual), (expected, stream))| {
            assert_eq!(actual, expected);
            (id, actual, stream)
        })
        .collect();
    fs::write(
        root.join("result.json"),
        serde_json::to_vec(&report).unwrap(),
    )
    .unwrap();
    fs::write(
        root.join("usbfs.json"),
        serde_json::to_vec(&controls).unwrap(),
    )
    .unwrap();
}
