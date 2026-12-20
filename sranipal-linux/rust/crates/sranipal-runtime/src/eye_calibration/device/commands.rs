//! Translate the supported HTC commands into canonical tracker arguments.
use super::Snapshot;
use sranipal_core::{calibration::Operation, control};

#[derive(Clone, Copy)]
pub(super) enum Command {
    Lens([f32; 6]),
    Start,
    Clear,
    Collect([f32; 3]),
    Compute,
    Stop,
    Reconcile(bool),
    Query,
    Save,
    Restore,
}

impl Command {
    pub(super) fn parse(command: i32, point: [f32; 3]) -> Result<Self, i32> {
        Ok(match command {
            7 => Self::Lens(control::lens_from_ipd(point[0]).map_err(|_| 1)?),
            8 => Self::Start,
            9 => Self::Clear,
            10 => Self::Collect(control::point_from_htc(point).map_err(|_| 1)?),
            11 => Self::Compute,
            12 => Self::Stop,
            13 if point[0] == 0.0 || point[0] == 1.0 => Self::Reconcile(point[0] == 1.0),
            14 => Self::Query,
            15 => Self::Save,
            16 => Self::Restore,
            _ => return Err(1),
        })
    }

    pub(super) fn arguments(self) -> Vec<u8> {
        match self {
            Self::Lens(v) => v.into_iter().flat_map(f32::to_le_bytes).collect(),
            Self::Collect(v) => {
                let mut args: Vec<_> = v.into_iter().flat_map(f32::to_le_bytes).collect();
                args.extend(3_u32.to_le_bytes()); // both eyes
                args
            }
            _ => Vec::new(),
        }
    }
}

#[derive(Clone, Copy)]
pub(super) enum Job {
    Sdk(Command),
    QueryState,
    Read(Snapshot, bool), // explicit (manual save) or automatic profile change
    ExplicitRestore,
    StopRestore,
}

impl Job {
    pub(super) fn background(self) -> bool {
        matches!(self, Self::Read(_, false))
    }
    fn wire(self) -> (u32, Option<Operation>) {
        use Operation::*;
        match self {
            Self::Sdk(Command::Lens(_)) => (1470, Some(SetLensConfiguration)),
            Self::Sdk(Command::Start) => (1010, Some(Start)),
            Self::Sdk(Command::Clear) => (1060, Some(Clear)),
            Self::Sdk(Command::Collect(_)) => (1031, Some(Collect)),
            Self::Sdk(Command::Compute) => (1070, Some(Compute)),
            Self::Sdk(Command::Stop) => (1020, Some(Stop)),
            Self::Read(_, false) => (1100, Some(RetrieveChangedProfile)),
            Self::Read(_, true) => (1100, Some(Retrieve)),
            Self::ExplicitRestore | Self::StopRestore => (1110, Some(Apply)),
            Self::QueryState => (1490, None),
            Self::Sdk(_) => unreachable!("local command has no wire request"),
        }
    }
    pub(super) fn opcode(self) -> u32 {
        self.wire().0
    }
    pub(super) fn operation(self) -> Option<Operation> {
        self.wire().1
    }
}

pub(super) fn tracker_state(status: u32, payload: &[u8]) -> Result<Option<bool>, String> {
    if status != 0 {
        return Err("Tracker state request failed".into());
    }
    let data = control::decode_reply(1490, 0, payload)
        .map_err(|e| format!("Invalid tracker state: {e:?}"))?;
    // The diagnostic query checks field 8 only, as in decode_tracker_state.
    let mut at = 4;
    let mut active = None;
    let word = |at| u32::from_le_bytes(data[at..at + 4].try_into().unwrap());
    for _ in 0..word(0) {
        let id = word(at);
        let size = word(at + 4) as usize;
        at += 8;
        if id == 8 {
            active = Some(match &data[at..at + size] {
                b"true" => true,
                b"false" => false,
                _ => return Err("Invalid calibration state".into()),
            });
        }
        at += size;
    }
    Ok(active)
}
