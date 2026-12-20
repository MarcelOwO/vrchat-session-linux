//! The SDK's sensitivity survives camera lifetimes. A real Set below one resets the
//! current filters even when the number is unchanged. A producer reattachment must
//! preserve those filters if the native supervisor already holds the acknowledged state.
use super::*;
use crate::{
    eye_parameters::exchange, eye_stream::gaze::DEFAULT_SENSITIVITY,
    file_callback_frames::family_ready,
};

#[derive(Clone, Copy)]
pub(super) struct CameraSetting {
    value: u64,
    explicit: bool,
    pub(super) restore: bool,
    force_set: bool,
    uncertain: bool,
}

impl Default for CameraSetting {
    fn default() -> Self {
        Self {
            value: DEFAULT_SENSITIVITY.to_bits(),
            explicit: false,
            restore: false,
            force_set: false,
            uncertain: false,
        }
    }
}

impl CameraSetting {
    pub(super) fn new_instance(&mut self, created: bool) {
        self.explicit = false;
        self.restore = created;
        self.force_set = false;
        self.uncertain = false;
    }
}

#[derive(Clone, Copy)]
pub(super) struct Restore {
    generation: u64,
    setting: CameraSetting,
}

impl State {
    pub(super) fn camera_restore(&self) -> Option<Restore> {
        if !matches!(self.family, Family::Camera) || !self.camera.restore {
            return None;
        }
        let branch = &self.branches[0];
        let acknowledged = branch.acknowledged?;
        if acknowledged.state.is_none() || branch.desired != Some(acknowledged) {
            return None;
        }
        Some(Restore {
            generation: acknowledged.generation,
            setting: self.camera,
        })
    }

    fn camera_generation(&self) -> Option<u64> {
        let branch = &self.branches[0];
        branch.handle?;
        Some(branch.desired?.generation)
    }

    fn set_factor(&mut self, generation: u64, value: f64, deferred: bool) {
        self.camera.value = value.to_bits();
        if self.camera_generation() == Some(generation) {
            self.camera.explicit = true;
            self.camera.force_set = deferred;
            self.camera.restore = deferred;
        }
    }
}

impl HostedLifecycle {
    pub(in crate::sdk_host) fn camera_generation(&self) -> Option<u64> {
        self.state.lock().unwrap().camera_generation()
    }

    pub(super) fn send_restore(
        &self,
        root: &Path,
        owner: &Arc<ProducerSocket>,
        restore: Restore,
        deadline: Instant,
    ) {
        let value = f64::from_bits(restore.setting.value);
        let request = if restore.setting.force_set {
            Request::HostedCameraSet(value)
        } else {
            Request::RestoreHostedCamera {
                value,
                explicit: restore.setting.explicit,
            }
        };
        let result = exchange_until(root, request, deadline);
        let mut state = self.state.lock().unwrap();
        if state.camera_generation() != Some(restore.generation)
            || !state
                .owner
                .as_ref()
                .is_some_and(|s| Arc::ptr_eq(s, owner) && s.current(root))
        {
            return;
        }
        match result {
            Ok(changed) => {
                if restore.setting.force_set || changed == 1.0 || state.camera.uncertain {
                    // The previous unqualified frame may reflect the replacement's default
                    // policy. Only captures produced under the restored state are usable.
                    state.branches[0].initialized_ns = now_ns();
                }
                state.camera.restore = false;
                state.camera.force_set = false;
                state.camera.uncertain = false;
            }
            Err(13) => {
                // The producer might have applied the command before losing the reply.
                // Retrying the idempotent restore avoids resetting its live filters twice.
                state.camera.force_set = false;
                state.camera.uncertain = true;
            }
            Err(1023) => {
                state.unavailable = state.owner.take();
            }
            Err(_) => {}
        }
    }

    /// Calls use the generation originally validated under the SDK registry lock.
    /// Serialize with lifecycle delivery while leaving other SDK reads independent.
    pub(in crate::sdk_host) fn camera_parameter(
        &self,
        root: &Path,
        generation: u64,
        value: Option<f64>,
    ) -> Result<f64, i32> {
        let _writer = self.writer.lock().unwrap();
        self.flush_locked(root, Instant::now() + Duration::from_millis(500));
        let mut state = self.state.lock().unwrap();
        if state.camera_generation() != Some(generation) {
            return Err(1011);
        }
        let native = state.owner.as_ref().is_some_and(|s| s.current(root));
        let declined = state.declined.as_ref().is_some_and(|s| s.current(root));
        let detached = !native
            && !declined
            && state.ever_native
            && (state.unavailable.as_ref().is_some_and(|s| s.current(root))
                || (ProducerSocket::open(root).is_none()
                    && (eye_hosted_camera_capable(root) || !family_ready(root, 11))));
        if (native || detached) && value.is_some_and(|v| !v.is_nan() && !(0.0..=1.0).contains(&v)) {
            return Err(1);
        }
        if detached {
            if let Some(v) = value {
                state.set_factor(generation, v, true);
            }
            return Ok(f64::from_bits(state.camera.value));
        }
        if native && (!state.seeds.is_empty() || !state.pending.is_empty() || state.camera.restore)
        {
            return if value.is_none() {
                Ok(f64::from_bits(state.camera.value))
            } else {
                Err(13)
            };
        }
        let request = match (native, value) {
            (true, Some(v)) => Request::HostedCameraSet(v),
            (true, None) => Request::HostedCameraGet,
            (false, Some(v)) => Request::Set(v),
            (false, None) => Request::Get,
        };
        drop(state);
        let result = exchange(root, request);
        let mut state = self.state.lock().unwrap();
        match result {
            Ok(answer) => {
                if let Some(v) = value {
                    state.set_factor(generation, v, false);
                }
                Ok(answer)
            }
            Err(1023) if native && state.camera_generation() == Some(generation) => {
                state.unavailable = state.owner.take();
                if let Some(v) = value {
                    state.set_factor(generation, v, true);
                }
                Ok(f64::from_bits(state.camera.value))
            }
            Err(code) => {
                if native
                    && value.is_some()
                    && code == 13
                    && state.camera_generation() == Some(generation)
                {
                    state.camera.restore = true;
                    state.camera.uncertain = true;
                }
                Err(code)
            }
        }
    }
}
