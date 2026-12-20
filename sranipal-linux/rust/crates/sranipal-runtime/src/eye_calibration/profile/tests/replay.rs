//! Replay platform control batches recorded by the Python profile comparison.
use super::*;
use crate::{
    eye_calibration::{device::Device, server::Control},
    eye_link::SessionTransport,
};
use serde::Deserialize;
use serde_json::{json, Value};
use sranipal_core::wire::{broker::Broker, Mode};
use std::num::NonZeroU32;

#[derive(Default)]
struct Transport(Vec<Vec<u8>>);

impl SessionTransport for Transport {
    fn write_bulk(&mut self, bytes: &[u8], _: f64) -> sranipal_usb::Result<usize> {
        self.0.push(bytes.to_owned());
        Ok(bytes.len())
    }
    fn read_bulk(&mut self, _: f64) -> sranipal_usb::Result<Option<Vec<u8>>> {
        unreachable!("the fixture supplies decoded USB batches")
    }
    fn close_channel(&mut self, _: u32, _: f64) -> sranipal_usb::Result<()> {
        unreachable!("this fixture exercises an established session")
    }
    fn close(&mut self) {}
}

#[derive(Deserialize)]
struct Step {
    file: Option<Vec<u8>>,
    command: Option<i32>,
    packets: Vec<Vec<u8>>,
}

#[derive(Deserialize)]
struct Trial {
    id: NonZeroU32,
    steps: Vec<Step>,
}

fn run(trial: Trial) -> Vec<Value> {
    let f = Fixture::new();
    let status = StartupCalibrationStatus {
        outcome: "disabled",
        rejection_status: None,
        write_pending: false,
        device_profile_id: None,
        profile_generation: 0,
        startup_profile_generation: None,
        device_calibration_active: None,
    };
    let mut device = Device::new(
        65544,
        30.,
        Profiles::new("serial".into(), Some(&f.root), &status),
        None,
    )
    .unwrap();
    let mut broker = Broker::starting_at(8, trial.id).unwrap();
    let mut usb = Transport::default();
    let mut output = Vec::new();
    for step in trial.steps {
        if let Some(bytes) = step.file {
            fs::write(&f.archive, bytes).unwrap();
        }
        if let Some(command) = step.command {
            device.submit(command, [0.; 3]).unwrap();
        }
        for bytes in step.packets {
            let packet = Packet {
                direction: 1,
                message: Message::decode(&bytes).unwrap(),
            };
            device
                .packet(&mut broker, Mode::Platform(0), &packet, 10.)
                .unwrap();
        }
        for _ in 0..3 {
            device
                .advance(&mut usb, &mut broker, Mode::Platform(0), 10., 11.)
                .unwrap();
        }
        let result = device
            .take_result()
            .map(|r| json!([r.outcome, r.raw, r.htc, r.followup]));
        let archive = fs::read(&f.archive).ok();
        output
            .push(json!({"writes":std::mem::take(&mut usb.0), "archive":archive,"result":result}));
    }
    output
}

#[test]
#[ignore = "the external Python profile comparison supplies its USB events"]
fn profile_dispatcher_for_external_comparison() {
    let root = PathBuf::from(std::env::var_os("SRANIPAL_TEST_PROFILE_TRACE").unwrap());
    let input: Vec<Trial> =
        serde_json::from_slice(&fs::read(root.join("input.json")).unwrap()).unwrap();
    let reports: Vec<_> = input.into_iter().map(run).collect();
    fs::write(
        root.join("observed.json"),
        serde_json::to_vec(&reports).unwrap(),
    )
    .unwrap();
}
