//! Master-port operations for independent SDK clients of file-backed producers.
mod snapshot;
use super::{
    hosted::{HostedLifecycle, Node},
    predictors::{version, CaptureFilter, Predictors},
};
use crate::{
    callback_hub::FileCallbackState,
    eye_parameters::{get_calibration_needed, PredictorCommand},
    file_callback_frames::{
        eye_image_capability, eye_wearable_only, family_ready, read_eye_snapshot, read_sdk_fields,
        EyeSnapshot, HostedRead,
    },
    master_wire::{
        field_sizes, ControlOperation, ControlReply, ControlRequest, LifecycleCommand,
        LifecycleRequest, MultiDataReply, MultiDataRequest, WireError,
    },
    module_registry::{Module, ModuleRegistry, ModuleState, Operation, INVALID_HANDLE},
};
use sranipal_core::tracking::{encode_clock_words, linux_sdk_clock};
use sranipal_v4l2::sys::{Kernel, System};
use std::{
    collections::BTreeMap,
    io,
    path::PathBuf,
    sync::{Mutex, MutexGuard},
    time::Duration,
};

const NO_DATA: i32 = 13;
const DEVICE_UNAVAILABLE: i32 = 1023;

pub struct Dispatch {
    root: PathBuf,
    state: Mutex<State>,
    predictors: Mutex<Predictors>,
    hosted: HostedLifecycle,
    camera: HostedLifecycle,
    capture_filters: [CaptureFilter; 2],
}

#[derive(Default)]
struct State {
    registry: ModuleRegistry,
    // Per module, remember observed producer readiness as well as the registry
    // lifetime so a resumed file writer can repeat its last capture sequence.
    callbacks: BTreeMap<i32, CallbackGeneration>,
}

struct CallbackGeneration {
    source: (u64, bool),
    revision: u64,
}

#[derive(Clone, Copy)]
pub struct CallbackToken {
    context_epoch: u64,
    handle: i32,
}

#[derive(Default)]
pub struct ClientState {
    eye_read: Option<PendingEye>,
    snapshot_epoch: Option<u64>,
}

struct PendingEye {
    next_sequence: u16,
    registry_revision: u64,
    snapshot: EyeSnapshot,
}

fn invalid_wire(e: WireError) -> io::Error {
    io::Error::new(
        io::ErrorKind::InvalidData,
        format!("invalid SDK master message: {e:?}"),
    )
}

fn module(registry: &ModuleRegistry, handle: i32) -> Result<&Module, i32> {
    if !registry.active() {
        return Err(-2);
    }
    registry.modules().get(&handle).ok_or(1011)
}

fn multi_reply(request: &MultiDataRequest, reply: MultiDataReply<'_>) -> io::Result<Vec<u8>> {
    let mut bytes = vec![0; request.reply_len(&reply).map_err(invalid_wire)?];
    request
        .write_reply(&reply, &mut bytes)
        .map_err(invalid_wire)?;
    Ok(bytes)
}

impl Dispatch {
    pub fn new(root: PathBuf) -> Self {
        Self {
            root,
            state: Mutex::new(State::default()),
            predictors: Mutex::new(Predictors::default()),
            hosted: HostedLifecycle::default(),
            camera: HostedLifecycle::camera(),
            capture_filters: Default::default(),
        }
    }

    fn lock(&self) -> MutexGuard<'_, State> {
        self.state.lock().expect("SDK registry lock poisoned")
    }

    fn hosted_module(&self, kind: i32) -> Option<(&HostedLifecycle, Node)> {
        if kind == 11 {
            Some((&self.camera, Node::Camera))
        } else {
            Some((&self.hosted, Node::Predictor(version(kind)?)))
        }
    }

    pub(super) fn hosted_read(&self, kind: i32) -> Option<HostedRead> {
        let (modules, node) = self.hosted_module(kind)?;
        modules.read(node)
    }

    pub(super) fn hosted_callback_read(&self, kind: i32) -> Option<HostedRead> {
        let (modules, node) = self.hosted_module(kind)?;
        modules.callback_read(node)
    }

    pub(super) fn refresh_predictors(&self) {
        self.camera.flush(&self.root, Duration::from_millis(100));
        self.hosted.flush(&self.root, Duration::from_millis(100));
        if self.hosted.pending() && self.hosted.native(&self.root) {
            return;
        }
        if let Ok(mut predictors) = self.predictors.try_lock() {
            predictors.refresh(&self.root);
        }
    }

    fn capture_filter(&self, v: sranipal_core::eye::Version) -> &CaptureFilter {
        &self.capture_filters[usize::from(v == sranipal_core::eye::Version::V2)]
    }

    pub(super) fn predictor_ready(&self, kind: i32, stamp: u64, actual: Option<bool>) -> bool {
        version(kind).is_none_or(|v| self.capture_filter(v).allows(stamp, actual))
    }

    pub(super) fn retire_predictors(&self) {
        let managed = self.hosted.native(&self.root);
        self.camera.retire(&self.root);
        self.hosted.retire(&self.root);
        let mut predictors = self.predictors.lock().unwrap();
        predictors.reset_all(&self.root, &self.capture_filters, managed);
    }

    fn available(&self, kind: i32) -> bool {
        if matches!(kind, 12 | 14) {
            eye_wearable_only(&self.root) == Some(false)
        } else {
            family_ready(&self.root, kind)
        }
    }

    pub fn callback_token(&self, kind: i32) -> Option<CallbackToken> {
        let state = self.lock();
        Some(CallbackToken {
            context_epoch: state.registry.output_epoch(),
            handle: state.registry.handle(kind)?,
        })
    }

    pub fn callback_state(&self, kind: i32, token: CallbackToken) -> FileCallbackState {
        let ready = self.available(kind);
        let mut state = self.lock();
        let registry = &state.registry;
        let (epoch, generation) = registry.output_generation(kind);
        let alive = token.context_epoch == epoch && registry.handle(kind) == Some(token.handle);
        let running = alive
            && ready
            && registry
                .modules()
                .get(&token.handle)
                .is_some_and(|m| m.state == ModuleState::Running);
        if !alive {
            return FileCallbackState {
                alive,
                running,
                generation,
            };
        }
        let source = (generation, ready);
        let observed = state.callbacks.entry(kind).or_insert(CallbackGeneration {
            source,
            revision: 0,
        });
        if observed.source != source {
            observed.source = source;
            observed.revision += 1;
        }
        FileCallbackState {
            alive,
            running,
            generation: observed.revision,
        }
    }

    pub fn request(
        &self,
        client: &mut ClientState,
        packet: &[u8],
        callback_port: impl FnMut(i32) -> u16,
    ) -> io::Result<Vec<u8>> {
        let header = packet
            .get(..14)
            .ok_or_else(|| invalid_wire(WireError::InvalidRequest))?;
        match u16::from_le_bytes([header[6], header[7]]) {
            snapshot::COMMAND => self.snapshot(client, packet),
            10..=16 => {
                let request = LifecycleRequest::parse(packet).map_err(invalid_wire)?;
                let (status, id) = self.lifecycle(&request, None);
                let mut out = vec![0; request.reply_len()];
                request
                    .write_reply(status, id, &mut out)
                    .map_err(invalid_wire)?;
                Ok(out)
            }
            17 | 18 => self.output(
                client,
                &MultiDataRequest::parse(packet).map_err(invalid_wire)?,
            ),
            _ => {
                let request = ControlRequest::parse(packet).map_err(invalid_wire)?;
                let offer = request.operation == ControlOperation::Register
                    && &packet[14..] == snapshot::OFFER;
                let (status, value) = self.control(&request, callback_port, client, offer);
                let mut out = vec![0; request.reply_len()];
                request
                    .write_reply(status, value, &mut out)
                    .map_err(invalid_wire)?;
                if offer && status == 0 {
                    out.extend_from_slice(snapshot::ACK);
                }
                Ok(out)
            }
        }
    }

    pub(super) fn stop_legacy_eye_modules(&self) {
        let stop = LifecycleRequest {
            process_id: 0,
            sequence: 0,
            command: LifecycleCommand::Stop,
            fields: [0; 3],
        };
        for kind in [11, 12] {
            self.lifecycle(&stop, Some(kind));
        }
    }

    fn lifecycle(&self, request: &LifecycleRequest, target_kind: Option<i32>) -> (i32, i32) {
        use LifecycleCommand::*;
        let [mut handle, destination, mode] = request.fields.map(i32::from);
        // Serialize predictor history changes and selections. Never hold the registry
        // while waiting on the producer; other SDK clients can keep reading.
        let mut predictors = matches!(request.command, Initialize | Destroy)
            .then(|| self.predictors.lock().unwrap());
        let mut state = self.lock();
        let registry = &mut state.registry;
        if !registry.active() {
            return (-2, INVALID_HANDLE);
        }
        // Resolve the desktop stop under the same lock as its registry mutation.
        // Clients can release the entire context and reuse its handles.
        if let Some(kind) = target_kind {
            let Some(current) = registry.handle(kind) else {
                return (0, INVALID_HANDLE);
            };
            handle = current;
        }
        let op = match request.command {
            Create => {
                if field_sizes(handle).is_none() {
                    return (if handle == 13 { -1 } else { 1 }, INVALID_HANDLE);
                }
                if matches!(handle, 12 | 14) {
                    match eye_wearable_only(&self.root) {
                        Some(true) => return (1018, INVALID_HANDLE),
                        Some(false) => (),
                        _ => return (DEVICE_UNAVAILABLE, INVALID_HANDLE),
                    }
                } else if !family_ready(&self.root, handle) {
                    return (DEVICE_UNAVAILABLE, INVALID_HANDLE);
                }
                Operation::Create(handle)
            }
            Link => Operation::Link {
                source: handle,
                destination,
                mode,
            },
            _ => {
                if request.command == Start {
                    if let Some(module) = registry.modules().get(&handle) {
                        if matches!(
                            module.state,
                            ModuleState::Initialized | ModuleState::Stopped
                        ) && !self.available(module.kind)
                        {
                            let status = if matches!(module.kind, 9 | 10 | 15) {
                                DEVICE_UNAVAILABLE
                            } else {
                                -2
                            };
                            return (status, INVALID_HANDLE);
                        }
                    }
                }
                Operation::Command {
                    handle,
                    command: request.command as i32,
                    pid: request.process_id,
                }
            }
        };
        let action = registry.modules().get(&handle).and_then(|module| {
            let v = version(module.kind)?;
            match (request.command, module.state) {
                (Destroy, _) => Some((v, PredictorCommand::Reset)),
                (Initialize, ModuleState::Created | ModuleState::Released) => {
                    Some((v, PredictorCommand::Reinitialize))
                }
                _ => None,
            }
        });
        if !self.camera.admits(registry, op) || !self.hosted.admits(registry, op) {
            return (NO_DATA, INVALID_HANDLE);
        }
        let before = registry.revision();
        let result = registry.apply(op);
        let changed = result.0 == 0 && registry.revision() != before;
        let camera_delivery = changed && self.camera.update(&self.root, registry);
        let deliver = changed && self.hosted.update(&self.root, registry);
        drop(state);
        if camera_delivery {
            self.camera.flush(&self.root, Duration::from_millis(24));
        }
        if deliver {
            self.hosted.flush(&self.root, Duration::from_millis(24));
        }
        if result.0 == 0 {
            if let (Some(predictors), Some((v, command))) = (&mut predictors, action) {
                predictors.lifecycle(
                    &self.root,
                    v,
                    command,
                    self.capture_filter(v),
                    self.hosted.native(&self.root),
                );
            }
        }
        result
    }

    fn control(
        &self,
        request: &ControlRequest,
        mut callback_port: impl FnMut(i32) -> u16,
        client: &mut ClientState,
        offer: bool,
    ) -> (i32, ControlReply) {
        use ControlOperation::*;
        let mut predictors = (request.operation == Destroy
            || matches!(request.operation, SetBool(_)) && request.parameter == 0)
            .then(|| self.predictors.lock().unwrap());
        let mut state = self.lock();
        let registry = &mut state.registry;
        let handle = i32::from(request.module_id);
        let parameter = request.parameter;
        match request.operation {
            Register => {
                client.snapshot_epoch = None;
                if !registry.active()
                    && !family_ready(&self.root, 11)
                    && !family_ready(&self.root, 9)
                {
                    return (-2, ControlReply::Empty);
                }
                let status = registry.apply(Operation::CreateContext).0;
                if offer && status == 0 {
                    client.snapshot_epoch = Some(registry.output_epoch());
                }
                (status, ControlReply::Empty)
            }
            Destroy => {
                client.snapshot_epoch = None;
                let status = registry.apply(Operation::DestroyContext).0;
                let camera_delivery = status == 0 && self.camera.update(&self.root, registry);
                let deliver = status == 0 && self.hosted.update(&self.root, registry);
                state.callbacks.clear();
                drop(state);
                if camera_delivery {
                    self.camera.flush(&self.root, Duration::from_millis(24));
                }
                if deliver {
                    self.hosted.flush(&self.root, Duration::from_millis(24));
                }
                if status == 0 {
                    let controls = predictors.as_mut().unwrap();
                    controls.reset_all(
                        &self.root,
                        &self.capture_filters,
                        self.hosted.native(&self.root),
                    );
                }
                (status, ControlReply::Empty)
            }
            ModuleInfo => {
                let mut record = [0_u8; 20];
                match module(registry, handle) {
                    Ok(m) => {
                        record[4] = if m.state == ModuleState::Running && !self.available(m.kind) {
                            0
                        } else {
                            m.state as u8
                        };
                        record[12..14].copy_from_slice(&callback_port(m.kind).to_le_bytes());
                        (0, ControlReply::ModuleInfo(record))
                    }
                    Err(code) => (code, ControlReply::ModuleInfo(record)),
                }
            }
            UnsupportedCalibration => (1, ControlReply::Empty),
            op => {
                let blank = match op {
                    GetBool => ControlReply::Bool(false),
                    GetDouble => ControlReply::Double(0.),
                    GetCalibration => ControlReply::Handle(0),
                    GetClock => ControlReply::Clock([0; 2]),
                    _ => ControlReply::Empty,
                };
                let m = match module(registry, handle) {
                    Ok(m) => m,
                    Err(code) => return (code, blank),
                };
                match (m.kind, parameter, op) {
                    // A negotiated Linux client can follow a replacement eye producer
                    // without reinitializing its camera or changing other owners.
                    (11, 0x5352, GetBool)
                        if client.snapshot_epoch == Some(registry.output_epoch()) =>
                    {
                        if m.state != ModuleState::Running
                            || !m.owners.contains(&request.process_id)
                        {
                            return (-1, blank);
                        }
                        match eye_image_capability(&self.root) {
                            Some(images) => (0, ControlReply::Bool(images)),
                            None => (NO_DATA, blank),
                        }
                    }
                    (11, 14, GetBool) => (0, ControlReply::Bool(family_ready(&self.root, 11))),
                    (11, 16, GetClock) => {
                        if !family_ready(&self.root, 11) {
                            return (DEVICE_UNAVAILABLE, blank);
                        }
                        match System.now_ns() {
                            Ok(ns) => {
                                let (lo, hi) = encode_clock_words(linux_sdk_clock(ns) as i64);
                                (0, ControlReply::Clock([lo, hi]))
                            }
                            Err(_) => (NO_DATA, blank),
                        }
                    }
                    (11, 2, GetDouble | SetDouble(_)) => {
                        let Some(generation) = self.camera.camera_generation() else {
                            return (NO_DATA, blank);
                        };
                        let value = if let SetDouble(v) = op { Some(v) } else { None };
                        drop(state);
                        match self.camera.camera_parameter(&self.root, generation, value) {
                            Ok(answer) if value.is_none() => (0, ControlReply::Double(answer)),
                            Ok(_) => (0, blank),
                            Err(code) => (code, blank),
                        }
                    }
                    (11, 4..=12, GetCalibration | SetCalibration { .. }) => {
                        drop(state);
                        super::calibration::forward(&self.root, parameter, op)
                    }
                    (11, 13, GetBool) => {
                        drop(state);
                        match get_calibration_needed(&self.root) {
                            Ok(needed) => (0, ControlReply::Bool(needed)),
                            Err(code) => (code, blank),
                        }
                    }
                    (kind @ (12 | 14), 0, SetBool(value @ (0 | 1))) => {
                        drop(state);
                        let v = version(kind).unwrap();
                        if self.hosted.native(&self.root)
                            && !self.hosted.prepare(&self.root, Node::Predictor(v))
                        {
                            return (NO_DATA, blank);
                        }
                        let result = predictors.as_mut().unwrap().set(
                            &self.root,
                            v,
                            value != 0,
                            self.capture_filter(v),
                        );
                        (result.err().unwrap_or(0), blank)
                    }
                    (11, 15, SetBool(0 | 1)) => {
                        drop(state);
                        (crate::eye_parameters::timesync::request(&self.root), blank)
                    }
                    _ => (1, blank),
                }
            }
        }
    }

    fn output(&self, client: &mut ClientState, request: &MultiDataRequest) -> io::Result<Vec<u8>> {
        use MultiDataReply::Status;
        let pending = client.eye_read.take();
        let handle = i32::from(request.module_id);
        let (kind, revision, continuation) = {
            let state = self.lock();
            let registry = &state.registry;
            let m = match module(registry, handle) {
                Ok(m) => m,
                Err(code) => return multi_reply(request, Status(code)),
            };
            if m.state == ModuleState::Created
                || (!request.sizes_only && m.state != ModuleState::Running)
            {
                return multi_reply(request, Status(-1));
            }
            let sizes = field_sizes(m.kind).expect("module kind checked at creation");
            if request
                .fields
                .iter()
                .any(|&field| usize::from(field) >= sizes.len())
            {
                return multi_reply(request, Status(1));
            }
            if request.sizes_only {
                let widths: Vec<_> = request
                    .fields
                    .iter()
                    .map(|&f| sizes[usize::from(f)] as u64)
                    .collect();
                return multi_reply(request, MultiDataReply::Sizes(&widths));
            }
            let continuation = match (m.kind, request.fields.as_slice()) {
                (11, [1, 2]) => true,
                (12 | 14, [2, 3, 0] | [2, 3, 0, 1]) => registry
                    .handle(11)
                    .is_some_and(|camera| registry.links().contains(&(camera, handle))),
                _ => false,
            };
            (m.kind, registry.read_revision(), continuation)
        };

        let mut next_eye = None;
        let fields = if matches!(kind, 11 | 12 | 14) {
            let pending = pending.filter(|p| p.next_sequence == request.sequence);
            if pending
                .as_ref()
                .is_some_and(|p| p.registry_revision != revision)
            {
                return multi_reply(request, Status(NO_DATA));
            }
            let snapshot = match pending.filter(|_| continuation) {
                Some(p) if p.snapshot.fresh() && self.available(kind) => Some(p.snapshot),
                Some(_) => None,
                None => read_eye_snapshot(&self.root).ok().flatten(),
            };
            snapshot.and_then(|source| {
                let selected = if kind == 11 && source.hosted_camera_capable()
                    || kind != 11 && source.hosted_capable()
                {
                    Some(source.module_output(kind, self.hosted_read(kind)?)?)
                } else {
                    None
                };
                let eye = selected.as_ref().unwrap_or(&source);
                if kind != 11
                    && (eye.wearable_only()
                        || !self.predictor_ready(kind, eye.stamp(), eye.prediction_mode(kind)))
                {
                    return None;
                }
                let values = eye.fields(kind, &request.fields)?;
                if kind == 11 && request.fields == [3] {
                    next_eye = Some(PendingEye {
                        next_sequence: request.sequence.wrapping_add(1),
                        registry_revision: revision,
                        snapshot: source,
                    });
                }
                Some(values)
            })
        } else {
            read_sdk_fields(&self.root, kind, &request.fields)
                .ok()
                .flatten()
        };
        let Some(fields) = fields else {
            return multi_reply(request, Status(NO_DATA));
        };
        // Reject data spanning a destroy/recreate, stop or re-link. Reading the
        // file and assembling large SDK replies never holds the registry lock.
        if self.lock().registry.read_revision() != revision {
            return multi_reply(request, Status(NO_DATA));
        }
        client.eye_read = next_eye;
        let parts: Vec<_> = fields.iter().map(Vec::as_slice).collect();
        multi_reply(request, MultiDataReply::Data(&parts))
    }
}

#[cfg(test)]
mod tests;
