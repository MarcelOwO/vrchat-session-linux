//! Mirror the SDK registry onto an independently scheduled stereo producer. Registry
//! operations enqueue in order. No request to a held producer owns the registry lock.
mod camera;
use crate::{
    eye_parameters::{exchange_until, HostedState, Request},
    file_callback_frames::{eye_hosted_camera_capable, eye_hosted_capable, HostedRead},
    module_registry::{ModuleRegistry, ModuleState, Operation},
};
use camera::CameraSetting;
use sranipal_core::eye::Version;
use sranipal_v4l2::sys::{Kernel, System};
use std::{
    collections::VecDeque,
    fs::{File, OpenOptions},
    os::unix::fs::{FileTypeExt, MetadataExt, OpenOptionsExt},
    path::Path,
    sync::{
        atomic::{AtomicU64, Ordering},
        Arc, Mutex,
    },
    time::{Duration, Instant},
};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Node {
    Camera,
    Predictor(Version),
}

impl Node {
    fn index(self) -> usize {
        match self {
            Self::Camera | Self::Predictor(Version::V1) => 0,
            Self::Predictor(Version::V2) => 1,
        }
    }

    fn kind(self) -> i32 {
        match self {
            Self::Camera => 11,
            Self::Predictor(Version::V1) => 12,
            Self::Predictor(Version::V2) => 14,
        }
    }

    fn request(self, state: HostedState) -> Request {
        match self {
            Self::Camera => Request::HostedCamera(state),
            Self::Predictor(v) => Request::Hosted(v, state),
        }
    }
}

#[derive(Clone, Copy, Default)]
enum Family {
    Camera,
    #[default]
    Predictors,
}

impl Family {
    fn nodes(self) -> &'static [Node] {
        match self {
            Self::Camera => &[Node::Camera],
            Self::Predictors => &[Node::Predictor(Version::V1), Node::Predictor(Version::V2)],
        }
    }
    fn capable(self, root: &Path) -> bool {
        match self {
            Self::Camera => eye_hosted_camera_capable(root),
            Self::Predictors => eye_hosted_capable(root),
        }
    }
}

fn now_ns() -> u64 {
    System.now_ns().expect("Linux monotonic publication clock")
}

fn generation() -> u64 {
    static LAST: AtomicU64 = AtomicU64::new(0);
    // Monotonic microseconds distinguish different host processes reusing module handles.
    LAST.fetch_max(now_ns() / 1000, Ordering::Relaxed);
    LAST.fetch_add(1, Ordering::Relaxed) % HostedState::MAX_GENERATION + 1
}

pub(super) struct ProducerSocket {
    inode: u64,
    device: u64,
    _pin: File,
}

impl ProducerSocket {
    pub(super) fn open(root: &Path) -> Option<Self> {
        let pin = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_PATH | libc::O_NOFOLLOW)
            .open(root.join(crate::eye_parameters::NAME))
            .ok()?;
        let meta = pin.metadata().ok()?;
        meta.file_type().is_socket().then_some(Self {
            inode: meta.ino(),
            device: meta.dev(),
            _pin: pin,
        })
    }

    pub(super) fn current(&self, root: &Path) -> bool {
        root.join(crate::eye_parameters::NAME)
            .symlink_metadata()
            .is_ok_and(|m| (m.dev(), m.ino()) == (self.device, self.inode))
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Update(Node, HostedState);

#[derive(Default)]
struct Branch {
    desired: Option<HostedState>,
    handle: Option<i32>,
    initialized_ns: u64,
    // Stop retains the last pollable sample but retires it from callback subscriptions.
    callbacks_since: u64,
    acknowledged: Option<HostedState>,
}

#[derive(Default)]
struct State {
    family: Family,
    branches: [Branch; 2],
    camera: CameraSetting,
    owner: Option<Arc<ProducerSocket>>,
    declined: Option<Arc<ProducerSocket>>,
    unavailable: Option<Arc<ProducerSocket>>,
    // A native supervisor can keep numerical histories while rebinding its socket.
    // Restore idle branches from their baselines and replay outstanding transitions in order.
    seeds: VecDeque<Update>,
    pending: VecDeque<Update>,
    ever_native: bool,
}

impl State {
    fn observe(&mut self, root: &Path) {
        if self.owner.as_ref().is_some_and(|owner| owner.current(root)) {
            return;
        }
        self.owner = None;
        self.seeds.clear();
        if self.unavailable.as_ref().is_some_and(|s| s.current(root)) {
            return;
        }
        self.unavailable = None;
        if self.declined.as_ref().is_some_and(|s| s.current(root)) {
            return;
        }
        self.declined = None;
        if !self.family.capable(root) {
            return;
        }
        let Some(owner) = ProducerSocket::open(root) else {
            return;
        };
        self.owner = Some(Arc::new(owner));
        if self.ever_native {
            let attached = now_ns();
            for branch in &mut self.branches {
                branch.callbacks_since = attached;
            }
        }
        self.ever_native = true;
        if matches!(self.family, Family::Camera) {
            self.camera.restore = true;
        }
        for &node in self.family.nodes() {
            let branch = &self.branches[node.index()];
            // All commands describe absolute state. When a reply was lost, replay the
            // outstanding edge itself; first seeding an older state could consume input twice.
            if !self.pending.iter().any(|u| u.0 == node) {
                if let Some(base) = branch.acknowledged.or(branch.desired) {
                    self.seeds.push_back(Update(node, base));
                }
            }
        }
    }

    // A zero generation denotes a new registry identity; assign its nonce only
    // after committing a real transition, including when handles are recycled.
    fn changes(&self, registry: &ModuleRegistry) -> [Option<(Option<i32>, Update)>; 2] {
        let camera = registry.handle(11);
        let running = camera.is_some_and(|h| registry.modules()[&h].state == ModuleState::Running);
        let mut changes = [None; 2];
        for (slot, &node) in self.family.nodes().iter().enumerate() {
            let branch = &self.branches[node.index()];
            let handle = registry.handle(node.kind());
            if branch.desired.is_none() && handle.is_none() {
                continue;
            }
            let generation = if handle.is_some() && handle != branch.handle {
                0
            } else {
                branch
                    .desired
                    .expect("existing or retired module")
                    .generation
            };
            let state = HostedState {
                generation,
                state: handle.map(|h| registry.modules()[&h].state),
                camera_running: node != Node::Camera && handle.is_some() && running,
                linked: node != Node::Camera
                    && camera
                        .zip(handle)
                        .is_some_and(|edge| registry.links().contains(&edge)),
            };
            changes[slot] =
                (branch.desired != Some(state)).then_some((handle, Update(node, state)));
        }
        changes
    }

    fn change(&mut self, node: Node, desired: HostedState) {
        if desired.state.is_none() {
            // The retired generation can no longer deliver output. Its tombstone
            // supersedes any unsent transitions and remains deliverable at capacity.
            self.pending.retain(|update| update.0 != node);
            self.seeds.retain(|update| update.0 != node);
        }
        self.branches[node.index()].desired = Some(desired);
        if self.ever_native {
            self.pending.push_back(Update(node, desired));
        }
    }

    fn active(&self) -> bool {
        !self.seeds.is_empty()
            || !self.pending.is_empty()
            || self.branches.iter().any(|b| b.handle.is_some())
    }
}

// At most two effective updates per operation. A stalled endpoint cannot grow
// the FIFO without bound while another SDK client repeatedly toggles its links.
const MAX_PENDING: usize = 1024;

#[derive(Default)]
pub(super) struct HostedLifecycle {
    state: Mutex<State>,
    writer: Mutex<()>,
}

impl HostedLifecycle {
    pub(super) fn camera() -> Self {
        Self {
            state: Mutex::new(State {
                family: Family::Camera,
                ..State::default()
            }),
            ..Self::default()
        }
    }

    pub(super) fn admits(&self, registry: &ModuleRegistry, op: Operation) -> bool {
        let state = self.state.lock().unwrap();
        if state.pending.len() + 2 <= MAX_PENDING
            || matches!(op, Operation::Command { command: 15, .. })
        {
            return true;
        }
        // In the uncommon saturation case, evaluate normal registry validation and
        // ownership before declining only an effective change to a live eye branch.
        let mut next = registry.clone();
        if next.apply(op).0 != 0 {
            return true;
        }
        let additional = state.changes(&next).into_iter().flatten().count();
        state.pending.len() + additional <= MAX_PENDING
    }

    /// Called with the SDK registry held immediately after a successful transition.
    pub(super) fn update(&self, root: &Path, registry: &ModuleRegistry) -> bool {
        let mut state = self.state.lock().unwrap();
        let mut changed = false;
        for (handle, Update(node, mut desired)) in state.changes(registry).into_iter().flatten() {
            if node == Node::Camera && (desired.generation == 0 || desired.state.is_none()) {
                state.camera.new_instance(desired.state.is_some());
            }
            let branch = &mut state.branches[node.index()];
            if desired.generation == 0 {
                desired.generation = generation();
                branch.initialized_ns = now_ns();
            } else if desired.state == Some(ModuleState::Initialized)
                && branch.desired.and_then(|s| s.state) != desired.state
            {
                branch.initialized_ns = now_ns();
            }
            if desired.state != Some(ModuleState::Running)
                && branch.desired.and_then(|s| s.state) != desired.state
            {
                branch.callbacks_since = now_ns();
            }
            branch.handle = handle;
            state.change(node, desired);
            changed = true;
        }
        if changed {
            state.observe(root);
        }
        changed && state.owner.is_some()
    }

    pub(super) fn read(&self, node: Node) -> Option<HostedRead> {
        self.read_token(node, false)
    }

    pub(super) fn callback_read(&self, node: Node) -> Option<HostedRead> {
        self.read_token(node, true)
    }

    fn read_token(&self, node: Node, callback: bool) -> Option<HostedRead> {
        let state = self.state.lock().unwrap();
        if state
            .pending
            .iter()
            .chain(&state.seeds)
            .any(|u| u.0 == node)
        {
            return None;
        }
        if node == Node::Camera && state.camera.restore && state.ever_native {
            return None;
        }
        let branch = &state.branches[node.index()];
        branch.handle?;
        Some(HostedRead {
            generation: branch.desired?.generation,
            initialized_ns: if callback {
                branch.initialized_ns.max(branch.callbacks_since)
            } else {
                branch.initialized_ns
            },
        })
    }

    /// A short attempt usually completes an SDK command before replying. Held captures
    /// can temporarily stop servicing the socket; the background worker drains the FIFO.
    pub(super) fn flush(&self, root: &Path, budget: Duration) {
        let Ok(_writer) = self.writer.try_lock() else {
            return;
        };
        self.flush_locked(root, Instant::now() + budget);
    }

    fn flush_locked(&self, root: &Path, deadline: Instant) {
        loop {
            let mut state = self.state.lock().unwrap();
            if !state.active() {
                return;
            }
            state.observe(root);
            let Some(owner) = state.owner.clone() else {
                return;
            };
            if Instant::now() >= deadline {
                return;
            }
            let seed = !state.seeds.is_empty();
            let Some(update) = state
                .seeds
                .front()
                .or_else(|| state.pending.front())
                .copied()
            else {
                let restore = state.camera_restore();
                drop(state);
                if let Some(restore) = restore {
                    self.send_restore(root, &owner, restore, deadline);
                }
                return;
            };
            drop(state);
            if let Err(code) = exchange_until(root, update.0.request(update.1), deadline) {
                // A previous writer's last marked frame can briefly coexist with a newly
                // bound older producer. An explicit unsupported-op reply retires this
                // endpoint from the native protocol until the socket is replaced.
                if matches!(code, 1 | 1023) {
                    let mut state = self.state.lock().unwrap();
                    if state.owner.as_ref().is_some_and(|s| Arc::ptr_eq(s, &owner)) {
                        let retired = state.owner.take();
                        if code == 1 {
                            state.declined = retired;
                        } else {
                            state.unavailable = retired;
                        }
                        state.seeds.clear();
                    }
                }
                return;
            }
            let mut state = self.state.lock().unwrap();
            if !state
                .owner
                .as_ref()
                .is_some_and(|s| Arc::ptr_eq(s, &owner) && s.current(root))
            {
                continue;
            }
            // Only this writer consumes the queue. Other clients can append lifecycle
            // requests, or notice a replacement socket while this request was in flight.
            let entry = if seed {
                &mut state.seeds
            } else {
                &mut state.pending
            };
            if entry.front() != Some(&update) {
                continue;
            }
            entry.pop_front();
            let branch = &mut state.branches[update.0.index()];
            if update.1.state != Some(ModuleState::Running)
                && branch
                    .desired
                    .is_some_and(|current| current.generation == update.1.generation)
                && branch.acknowledged.and_then(|prior| prior.state) != update.1.state
            {
                // Acquire the cutoff after the producer has actually paused. Captures
                // it published between the SDK request and its acknowledgement are
                // also retired; an ensuing real Start may publish a queued input.
                branch.callbacks_since = now_ns();
            }
            branch.acknowledged = Some(update.1);
        }
    }

    pub(super) fn native(&self, root: &Path) -> bool {
        let state = self.state.lock().unwrap();
        !state.declined.as_ref().is_some_and(|s| s.current(root))
            && (state.owner.as_ref().is_some_and(|s| s.current(root)) || state.family.capable(root))
    }

    pub(super) fn prepare(&self, root: &Path, node: Node) -> bool {
        let deadline = Instant::now() + Duration::from_millis(500);
        loop {
            self.flush(root, Duration::from_millis(24));
            if self.read(node).is_some() {
                return true;
            }
            if Instant::now() >= deadline {
                return false;
            }
            std::thread::sleep(Duration::from_millis(1));
        }
    }

    pub(super) fn pending(&self) -> bool {
        let state = self.state.lock().unwrap();
        !state.pending.is_empty() || !state.seeds.is_empty()
    }

    pub(super) fn retire(&self, root: &Path) {
        self.update(root, &ModuleRegistry::default());
        self.flush(root, Duration::from_millis(500));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn saturation_preserves_validation_and_pid_state_and_allows_retirement() {
        let graph = HostedLifecycle::default();
        let mut registry = ModuleRegistry::default();
        registry.apply(Operation::CreateContext);
        let handle = registry.apply(Operation::Create(12)).1;
        let operation = |command, pid| Operation::Command {
            handle,
            command,
            pid,
        };
        registry.apply(operation(11, 1));
        registry.apply(operation(12, 1));
        registry.apply(operation(12, 2));
        let state = HostedState {
            generation: 1,
            state: Some(ModuleState::Running),
            camera_running: false,
            linked: false,
        };
        {
            let mut inner = graph.state.lock().unwrap();
            inner.ever_native = true;
            inner.branches[0].desired = Some(state);
            inner.branches[0].handle = Some(handle);
            inner.pending = vec![Update(Node::Predictor(Version::V1), state); MAX_PENDING].into();
        }
        assert!(graph.admits(&registry, operation(13, 1))); // the other owner keeps it running
        assert!(graph.admits(&registry, operation(14, 1))); // ordinary invalid-state result
        assert!(!graph.admits(&registry, operation(13, 0))); // effective Stop exceeds capacity
        assert!(graph.admits(&registry, operation(15, 0)));
        registry.apply(operation(15, 0));
        let dir = super::super::tests::Directory::new();
        graph.update(&dir.0, &registry);
        let inner = graph.state.lock().unwrap();
        assert_eq!(inner.pending.len(), 1);
        assert_eq!(inner.pending[0].1.state, None);
    }
}
