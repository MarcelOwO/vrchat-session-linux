//! Global ViveSR context, module identities, lifecycle and PID ownership.
//! The host checks device availability before applying an actual Start.
use std::collections::{BTreeMap, BTreeSet};

const NOT_READY: i32 = -2;
const UNKNOWN_MODULE: i32 = 1011;
const INVALID_STATE: i32 = 1021;
pub const INVALID_HANDLE: i32 = i32::MIN;

#[repr(u32)]
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ModuleState {
    Created = 0,
    Initialized = 1,
    Running = 2,
    Stopped = 3,
    Released = 4,
}

#[derive(Clone, Debug)]
pub struct Module {
    pub kind: i32,
    pub state: ModuleState,
    pub owners: BTreeSet<u32>,
}

#[derive(Clone, Copy, Debug)]
pub enum Operation {
    CreateContext,
    DestroyContext,
    Create(i32),
    Command {
        handle: i32,
        command: i32,
        pid: u32,
    },
    Link {
        source: i32,
        destination: i32,
        mode: i32,
    },
}

#[derive(Clone, Debug, Default)]
pub struct ModuleRegistry {
    active: bool,
    revision: u64,
    read_revision: u64,
    output_epoch: u64,
    next_handle: i32,
    by_kind: BTreeMap<i32, i32>,
    modules: BTreeMap<i32, Module>,
    links: BTreeSet<(i32, i32)>,
    output_generations: BTreeMap<i32, u64>,
}

impl ModuleRegistry {
    pub fn active(&self) -> bool {
        self.active
    }

    pub fn revision(&self) -> u64 {
        self.revision
    }

    /// Pending SDK reads survive owner joins and departures while a module runs.
    pub fn read_revision(&self) -> u64 {
        self.read_revision
    }

    pub fn output_epoch(&self) -> u64 {
        self.output_epoch
    }

    pub fn output_generation(&self, kind: i32) -> (u64, u64) {
        (
            self.output_epoch,
            self.output_generations.get(&kind).copied().unwrap_or(0),
        )
    }

    pub fn output_generations(&self) -> &BTreeMap<i32, u64> {
        &self.output_generations
    }

    pub fn modules(&self) -> &BTreeMap<i32, Module> {
        &self.modules
    }

    pub fn handle(&self, kind: i32) -> Option<i32> {
        self.by_kind.get(&kind).copied()
    }

    pub fn links(&self) -> &BTreeSet<(i32, i32)> {
        &self.links
    }

    /// Return the SDK status and (for Create only) its module handle.
    pub fn apply(&mut self, op: Operation) -> (i32, i32) {
        use Operation::*;
        // All other generations advance at most once per revision. Fail closed
        // rather than allowing any old client snapshot to become current again.
        if self.revision == u64::MAX {
            return (1, INVALID_HANDLE);
        }
        let status = match op {
            CreateContext => {
                if !self.active {
                    self.active = true;
                    self.record_change(true);
                }
                0
            }
            DestroyContext => {
                *self = Self {
                    revision: self.revision + 1,
                    read_revision: self.read_revision + 1,
                    output_epoch: self.output_epoch + 1,
                    ..Self::default()
                };
                0
            }
            _ if !self.active => NOT_READY,
            Create(kind) => return self.create(kind),
            Command {
                handle,
                command,
                pid,
            } => self.command(handle, command, pid),
            Link {
                source,
                destination,
                mode,
            } => self.link(source, destination, mode),
        };
        (status, INVALID_HANDLE)
    }

    fn record_change(&mut self, invalidate_reads: bool) {
        self.revision += 1;
        self.read_revision += u64::from(invalidate_reads);
    }

    fn create(&mut self, kind: i32) -> (i32, i32) {
        if let Some(handle) = self.handle(kind) {
            return (0, handle);
        }
        if self.next_handle > i32::from(i16::MAX) {
            return (1, INVALID_HANDLE);
        }
        let handle = self.next_handle;
        self.next_handle += 1;
        self.by_kind.insert(kind, handle);
        self.modules.insert(
            handle,
            Module {
                kind,
                state: ModuleState::Created,
                owners: BTreeSet::new(),
            },
        );
        self.record_change(true);
        (0, handle)
    }

    fn command(&mut self, handle: i32, command: i32, pid: u32) -> i32 {
        use ModuleState::*;
        let Some(module) = self.modules.get_mut(&handle) else {
            return UNKNOWN_MODULE;
        };
        let kind = module.kind;
        let old_state = module.state;
        let mut ownership_changed = false;
        match (command, old_state) {
            (11, Created | Initialized | Released) => module.state = Initialized,
            (12, Initialized | Running | Stopped) => {
                module.state = Running;
                ownership_changed = pid != 0 && module.owners.insert(pid);
            }
            (13, Running) => {
                ownership_changed = pid != 0 && module.owners.remove(&pid);
                // PID zero stops the worker and preserves its nonzero owners.
                if pid == 0 || module.owners.is_empty() {
                    module.state = Stopped;
                }
            }
            (13, Stopped) => return 0,
            (14, Stopped | Released) => module.state = Released,
            (15, _) => {
                self.modules.remove(&handle);
                self.by_kind.remove(&kind);
                self.links
                    .retain(|&(src, dst)| src != handle && dst != handle);
                self.record_change(true);
                *self.output_generations.entry(kind).or_default() += 1;
                return 0;
            }
            (11..=14, _) => return INVALID_STATE,
            _ => return 1,
        }
        let transitioned = module.state != old_state;
        if ownership_changed || transitioned {
            self.record_change(transitioned);
        }
        if transitioned {
            *self.output_generations.entry(kind).or_default() += 1;
        }
        0
    }

    fn link(&mut self, source: i32, destination: i32, mode: i32) -> i32 {
        let (Some(camera), Some(predictor)) =
            (self.modules.get(&source), self.modules.get(&destination))
        else {
            return UNKNOWN_MODULE;
        };
        if !(-1..=1).contains(&mode) {
            return 1013;
        }
        if camera.state == ModuleState::Created || predictor.state == ModuleState::Created {
            return 1014;
        }
        if !matches!((camera.kind, predictor.kind), (11, 12 | 14) | (9, 10 | 15)) {
            return 1;
        }
        let edge = (source, destination);
        let changed = if mode == -1 {
            self.links.remove(&edge)
        } else {
            self.links.insert(edge)
        };
        if changed {
            self.record_change(true);
        }
        0
    }
}

#[cfg(test)]
mod tests;
