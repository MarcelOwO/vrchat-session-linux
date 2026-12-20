use super::*;
use crate::eye_device::CalibrationApi;
use crate::eye_stream::tests::{
    binocular_gaze, binocular_gaze_with_origins, centered_fitting_gaze,
};

fn transfer(words: [u32; 5], payload: Vec<u8>) -> Vec<u8> {
    wrap(&Message { words, payload }.encode().unwrap(), 1, false).unwrap()
}

/// Test kernel peer. All paths and transfers are confined to the fixture.
#[derive(Debug)]
pub(super) struct SimulatedDevice {
    root: PathBuf,
    scenario: String,
    sequence: u32,
    collected: usize,
    closing: bool,
    remainder: Vec<u8>,
    response: Vec<u8>,
}

impl SimulatedDevice {
    pub(super) fn request(&mut self, packet: &Message) -> io::Result<()> {
        let [kind, id, _, op, _] = packet.words;
        assert_eq!(kind, 0x51);
        assert!(
            self.response.is_empty() && self.remainder.is_empty(),
            "overlapping calibration writes"
        );
        let path = self.root.join(format!("request-{id}.bin"));
        assert!(!path.exists(), "USB request {id} was sent twice");
        if op == 1031 {
            fs::write(
                self.root.join(format!("collect-{id}.ns")),
                crate::monotonic_ns().unwrap().to_string(),
            )?;
        }
        fs::write(path, packet.encode().unwrap())?;
        if matches!(
            (self.scenario.as_str(), op),
            ("restart-different-id", 1110) | ("restart-same-id", 1220)
        ) {
            // Let the already initialized SDK poll before the restore or subscribe ACK.
            fs::write(self.root.join("hold"), b"")?;
        }
        if self.scenario == "write-loss" && op == 1010 {
            // The tracker saw the bytes, but the submitting usbfs call failed.
            return Err(io::Error::from_raw_os_error(libc::EIO));
        }
        let mut status = 0;
        let payload = match op {
            1200 => stream_catalogue(false),
            1020 if matches!(
                self.scenario.as_str(),
                "stop-already-inactive"
                    | "presenter-stop-already-inactive"
                    | "presenter-cancel-already-inactive"
            ) =>
            {
                status = sranipal_core::calibration::status::PROTOCOL_STATE_ERROR;
                vec![]
            }
            1220 | 1470 | 1010 | 1060 | 1020 => vec![],
            1070 => {
                status = match self.scenario.as_str() {
                    "presenter-rejected-compute" => 0x20000508,
                    "presenter-failed-compute" => 0x20000502,
                    _ => 0,
                };
                vec![]
            }
            1031 => {
                self.collected += 1;
                let reject = match self.scenario.as_str() {
                    "presenter-last-rejected" | "presenter-cancel-already-inactive" => {
                        self.collected == 5
                    }
                    "five-target" | "restore" | "presenter-first-rejected" => self.collected == 1,
                    _ => false,
                };
                if reject {
                    status = 0x20000508;
                }
                vec![]
            }
            1100 => control::command_payload(1110, b"native tracker calibration").unwrap(),
            1110 => {
                if self.scenario == "rejected-restore" {
                    status = 0x20000508;
                }
                vec![]
            }
            1230 => {
                self.closing = true;
                vec![]
            }
            _ => panic!("unexpected USB calibration opcode {op}"),
        };
        self.response = transfer([0x52, id, 0, op, status], payload);
        if op == 1020 && matches!(self.scenario.as_str(), "five-target" | "presenter-success") {
            self.response
                .extend(transfer([0x4e, 0, 0, 3220, 0], scalar(45)));
        }
        // Deliver a wrong-ID reply before the real one, even when the fixture
        // is holding the latter. The host must continue publishing fresh gaze.
        if !self.closing {
            self.remainder = transfer([0x52, id + 2000, 0, op, 0], vec![]);
        }
        Ok(())
    }

    pub(super) fn next_transfer(&mut self) -> io::Result<Option<Vec<u8>>> {
        if self.root.join("unplug").exists() {
            return Err(io::Error::from_raw_os_error(libc::ENODEV));
        }
        if self.scenario == "queued-start" && self.root.join("changed-profile").exists() {
            fs::remove_file(self.root.join("changed-profile"))?;
            return Ok(Some(transfer([0x4e, 0, 0, 3220, 0], scalar(42))));
        }
        // Replies can arrive in the same read as a notification or gaze.
        if !self.remainder.is_empty() {
            return Ok(Some(std::mem::take(&mut self.remainder)));
        }
        if !self.response.is_empty() && (self.closing || !self.root.join("hold").exists()) {
            let mut bytes = std::mem::take(&mut self.response);
            self.remainder = bytes.split_off(13);
            return Ok(Some(bytes));
        }
        if self.closing {
            return Ok(None);
        }
        std::thread::sleep(Duration::from_millis(3));
        self.sequence += 1;
        let x = if self.sequence % 2 == 1 { 8192 } else { -8192 };
        let gaze = if self.scenario.starts_with("presenter-") {
            centered_fitting_gaze(self.sequence)
        } else if self.scenario.starts_with("restart-") {
            binocular_gaze_with_origins(self.sequence, x)
        } else {
            binocular_gaze(self.sequence, x)
        };
        Ok(Some(transfer(gaze.message.words, gaze.message.payload)))
    }
}

#[test]
#[ignore = "runs the native acquisition loop with an external SDK calibration client"]
fn calibration_for_external_reader() {
    let root = PathBuf::from(std::env::var_os("SRANIPAL_TEST_ACQUISITION_EXCHANGE").unwrap());
    let scenario = fs::read_to_string(root.join("scenario")).unwrap();
    let (mut config, mut tracker) = setup(&root, Fault::None);
    let restart_id = match scenario.as_str() {
        "restart-different-id" => Some(12),
        "restart-same-id" => Some(45),
        _ => None,
    };
    let data = if restart_id.is_some() {
        // Fresh process and USB state, with the original user profile and public frame directory.
        root.parent().unwrap()
    } else {
        &root
    };
    config.frame_dir = data.join("frames");
    config.calibration_api = CalibrationApi::Local(data.join("profiles"));
    config.acquisition.startup.request_timeout = if scenario == "timeout" { 0.4 } else { 5.0 };
    config.duration = Some(Duration::from_secs(90));
    if restart_id.is_some() {
        config.acquisition.calibration =
            crate::eye_startup::CalibrationPolicy::SavedProfile(data.join("profiles"));
        handshake_metadata(&mut tracker);
    } else {
        handshake(&mut tracker);
    }
    // Deliver the ID before state retrieval completes on restart. The peer then
    // answers the actual runtime's choice of apply, catalogue and subscription.
    let reply = tracker.usb.fragments.pop_back().unwrap();
    let mut initial = transfer([0x4e, 0, 0, 3220, 0], scalar(restart_id.unwrap_or(0)));
    initial.extend(reply);
    tracker.usb.fragments.push_back(initial);
    let audit = tracker.audit.clone();
    audit.lock().unwrap().calibration = Some(SimulatedDevice {
        root: root.clone(),
        scenario,
        sequence: 0,
        collected: 0,
        closing: false,
        remainder: Vec::new(),
        response: Vec::new(),
    });
    let mut clock = checked_clock(&tracker.usb);
    let report = run_generation(config, tracker, &mut clock, &mut || {
        root.join("stop").exists()
    });
    fs::write(
        root.join("device-result.json"),
        serde_json::to_vec(&report).unwrap(),
    )
    .unwrap();
}
