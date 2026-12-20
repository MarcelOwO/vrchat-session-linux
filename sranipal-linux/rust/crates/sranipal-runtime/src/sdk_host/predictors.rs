//! Retain the SDK modules' independent selections while their producer is replaced.
//! Only the producer can acknowledge that it has changed its private inference state.
use super::hosted::ProducerSocket;
use crate::{
    eye_parameters::{exchange, PredictorCommand, Request},
    file_callback_frames::eye_image_capability,
};
use sranipal_core::eye::Version;
use sranipal_v4l2::sys::{Kernel, System};
use std::{
    path::Path,
    sync::atomic::{AtomicU64, Ordering},
};

pub(super) fn version(kind: i32) -> Option<Version> {
    match kind {
        12 => Some(Version::V1),
        14 => Some(Version::V2),
        _ => None,
    }
}

/// For each projection mode, the last capture timestamp that the SDK can return.
/// A successful setter changes future captures while preserving already acquired
/// frames. Reattachment must never extend the old mode's cutoff.
pub(super) struct CaptureFilter {
    allowed_until: [AtomicU64; 3], // continuous/default, private model, private bypass
}

impl Default for CaptureFilter {
    fn default() -> Self {
        Self {
            allowed_until: std::array::from_fn(|_| AtomicU64::new(u64::MAX)),
        }
    }
}

impl CaptureFilter {
    fn index(mode: Option<bool>) -> usize {
        match mode {
            None => 0,
            Some(false) => 1,
            Some(true) => 2,
        }
    }

    fn select(&self, mode: Option<bool>, prior_cutoff: u64) {
        let selected = Self::index(mode);
        for (index, limit) in self.allowed_until.iter().enumerate() {
            if index != selected {
                limit.fetch_min(prior_cutoff, Ordering::Release);
            }
        }
        self.allowed_until[selected].store(u64::MAX, Ordering::Release);
    }

    pub(super) fn allows(&self, stamp: u64, mode: Option<bool>) -> bool {
        let cutoff = self.allowed_until[Self::index(mode)].load(Ordering::Acquire);
        cutoff != 0 && stamp <= cutoff
    }
}

#[derive(Default)]
struct Selection {
    bypass: Option<bool>,
    pending_history: Option<PredictorCommand>,
    applied: bool,
}

impl Selection {
    fn controlled(&self) -> bool {
        self.bypass.is_some() || self.pending_history.is_some()
    }

    fn reconcile(&mut self, root: &Path, version: Version) -> Result<(), i32> {
        if let Some(bypass) = self.bypass.filter(|_| !self.applied) {
            exchange(
                root,
                Request::Predictor(version, PredictorCommand::SetBypass(bypass)),
            )?;
            self.applied = true;
        }
        if let Some(command) = self.pending_history {
            exchange(root, Request::Predictor(version, command))?;
            self.pending_history = None;
        }
        Ok(())
    }
}

#[derive(Default)]
pub(super) struct Predictors {
    branches: [Selection; 2],
    // Pin the socket inode, including across unlink, so inode reuse cannot disguise a restart.
    owner: Option<ProducerSocket>,
}

impl Predictors {
    fn branch(&mut self, version: Version) -> &mut Selection {
        &mut self.branches[usize::from(version == Version::V2)]
    }

    fn observe_owner(&mut self, root: &Path) -> bool {
        if self.owner.as_ref().is_some_and(|s| s.current(root)) {
            return true;
        }
        let Some(owner) = ProducerSocket::open(root) else {
            return false;
        };
        self.owner = Some(owner);
        for branch in &mut self.branches {
            branch.applied = false;
        }
        true
    }

    fn ready(&mut self, root: &Path) -> Result<(), i32> {
        let images = eye_image_capability(root).ok_or(1023)?;
        if !self.observe_owner(root) {
            return Err(1023);
        }
        if !images {
            return Err(13);
        }
        Ok(())
    }

    pub(super) fn set(
        &mut self,
        root: &Path,
        version: Version,
        enabled: bool,
        filter: &CaptureFilter,
    ) -> Result<(), i32> {
        self.ready(root)?;
        let branch = self.branch(version);
        if branch.pending_history.is_some() {
            branch.reconcile(root, version)?;
        }
        let result = exchange(
            root,
            Request::Predictor(version, PredictorCommand::SetBypass(enabled)),
        );
        match result {
            Ok(_) => {
                if branch.bypass != Some(enabled) || !branch.applied {
                    let prior_cutoff = if branch.applied || branch.bypass.is_none() {
                        System.now_ns().unwrap_or(0)
                    } else {
                        0
                    };
                    filter.select(Some(enabled), prior_cutoff);
                }
                branch.bypass = Some(enabled);
                branch.applied = true;
                Ok(())
            }
            Err(code) => {
                // A lost reply can follow an applied change. Restore the last acknowledged
                // selection (or retire an unacknowledged first selection) on the next turn.
                if code == 13 {
                    branch.applied = false;
                    if branch.bypass.is_none() {
                        filter.select(None, 0);
                        branch.pending_history = Some(PredictorCommand::Reset);
                    }
                }
                Err(code)
            }
        }
    }

    pub(super) fn lifecycle(
        &mut self,
        root: &Path,
        version: Version,
        command: PredictorCommand,
        filter: &CaptureFilter,
        managed: bool,
    ) {
        let branch = self.branch(version);
        if branch.bypass.is_none() {
            return;
        }
        if command == PredictorCommand::Reset {
            filter.select(None, 0);
            branch.bypass = None;
            branch.applied = false;
        }
        if managed {
            branch.pending_history = None;
            return;
        }
        branch.pending_history = Some(command);
        if self.ready(root).is_ok() {
            let _ = self.branch(version).reconcile(root, version);
        }
    }

    pub(super) fn reset_all(&mut self, root: &Path, filters: &[CaptureFilter; 2], managed: bool) {
        for v in [Version::V1, Version::V2] {
            self.lifecycle(
                root,
                v,
                PredictorCommand::Reset,
                &filters[usize::from(v == Version::V2)],
                managed,
            );
        }
    }

    pub(super) fn refresh(&mut self, root: &Path) {
        if !self.branches.iter().any(Selection::controlled) || !self.observe_owner(root) {
            return;
        }
        let pending = self.branches.iter().any(|branch| {
            branch.pending_history.is_some() || (branch.bypass.is_some() && !branch.applied)
        });
        if pending && eye_image_capability(root) == Some(true) {
            for version in [Version::V1, Version::V2] {
                let _ = self.branch(version).reconcile(root, version);
            }
        }
    }
}
