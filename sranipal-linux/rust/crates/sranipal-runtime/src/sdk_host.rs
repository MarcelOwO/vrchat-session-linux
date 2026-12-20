//! Standalone ViveSR service for eye and facial producers publishing SDK frames.
mod calibration;
mod desktop_settings;
pub mod dispatch;
mod hosted;
mod listener;
mod predictors;

use crate::{
    callback_hub::serve_file_callback,
    file_callback_frames::FileCallbackCursor,
    master_listener::MasterListener,
    master_transport::{serve_alive, MasterPeer},
    publication::ports::{PortAnnouncement, PortFamily},
};
use desktop_settings::DesktopEyeSettings;
use dispatch::{ClientState, Dispatch};
use listener::Endpoint;
use std::{
    collections::HashMap,
    io,
    path::Path,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};

fn bind(port: u16) -> io::Result<MasterListener> {
    MasterListener::bind(port, libc::SOMAXCONN)
}

struct CallbackPorts {
    root: std::path::PathBuf,
    dispatch: Arc<Dispatch>,
    endpoints: Mutex<HashMap<i32, Endpoint>>,
}

impl CallbackPorts {
    fn for_module(&self, kind: i32) -> u16 {
        // Module-info requests serialize registry changes. Never look up the
        // module or wait for a client on this thread while allocating its port.
        let mut endpoints = self.endpoints.lock().unwrap();
        if let Some(endpoint) = endpoints.get(&kind) {
            if endpoint.running() {
                return endpoint.port();
            }
            endpoints.remove(&kind);
        }
        for port in 9000..10000 {
            let listener = match bind(port) {
                Ok(listener) => listener,
                Err(e) if e.kind() == io::ErrorKind::AddrInUse => continue,
                Err(_) => return 0,
            };
            let dispatch = self.dispatch.clone();
            let root = self.root.clone();
            let endpoint = Endpoint::start(listener, "sdk-callback", move |fd| {
                let Some(token) = dispatch.callback_token(kind) else {
                    return Ok(());
                };
                let mut cursor = FileCallbackCursor::new(root.clone(), kind, &[2, 1])?;
                if matches!(kind, 11 | 12 | 14) {
                    let modules = dispatch.clone();
                    cursor.set_module_generation(move || modules.hosted_callback_read(kind));
                }
                if matches!(kind, 12 | 14) {
                    let host = dispatch.clone();
                    cursor.set_prediction_filter(move |stamp, mode| {
                        host.predictor_ready(kind, stamp, mode)
                    });
                }
                serve_file_callback(fd, &mut cursor, || dispatch.callback_state(kind, token))
            });
            return match endpoint {
                Ok(endpoint) => {
                    endpoints.insert(kind, endpoint);
                    port
                }
                Err(_) => 0,
            };
        }
        0
    }

    fn shutdown(&self) -> io::Result<()> {
        let endpoints = std::mem::take(&mut *self.endpoints.lock().unwrap());
        for endpoint in endpoints.values() {
            endpoint.stop();
        }
        let mut result = Ok(());
        for mut endpoint in endpoints.into_values() {
            result = result.and(endpoint.join());
        }
        result
    }
}

pub struct SdkHost {
    announcement: Option<PortAnnouncement>,
    master: Endpoint,
    alive: Endpoint,
    callbacks: Arc<CallbackPorts>,
    stop_controls: Arc<AtomicBool>,
    controls: Option<JoinHandle<()>>,
    desktop_eye_enabled_at_start: Option<bool>,
}

impl SdkHost {
    /// Start both listeners before atomically announcing their ports. An
    /// explicit port is reserved before an ephemeral bind can claim it.
    pub fn start(root: &Path, master: u16, alive: u16) -> io::Result<Self> {
        Self::start_with_settings(root, master, alive, None)
    }

    /// Run the desktop executable's periodic eye-setting check as well as the SDK service.
    pub fn start_desktop(root: &Path, master: u16, alive: u16) -> io::Result<Self> {
        Self::start_with_settings(
            root,
            master,
            alive,
            Some(DesktopEyeSettings::from_environment()),
        )
    }

    fn start_with_settings(
        root: &Path,
        master: u16,
        alive: u16,
        settings: Option<DesktopEyeSettings>,
    ) -> io::Result<Self> {
        if master != 0 && master == alive {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "master and alive ports must differ",
            ));
        }
        let (master, alive) = if master == 0 && alive != 0 {
            let alive = bind(alive)?;
            (bind(0)?, alive)
        } else {
            (bind(master)?, bind(alive)?)
        };
        let dispatch = Arc::new(Dispatch::new(root.to_path_buf()));
        let callbacks = Arc::new(CallbackPorts {
            root: root.to_path_buf(),
            dispatch: dispatch.clone(),
            endpoints: Mutex::new(HashMap::new()),
        });
        let ports = callbacks.clone();
        let master = Endpoint::start(master, "sdk-master", move |fd| {
            let mut peer = MasterPeer::accept(fd, None)?;
            let mut client = ClientState::default();
            while let Some(packet) = peer.read_request()? {
                let reply = dispatch.request(&mut client, packet, |kind| ports.for_module(kind))?;
                peer.reply(&reply)?;
            }
            Ok(())
        })?;
        let alive = Endpoint::start(alive, "sdk-alive", |fd| serve_alive(fd, None))?;
        let announcement =
            PortAnnouncement::publish(root, PortFamily::Eye, master.port(), alive.port())?;
        let stop_controls = Arc::new(AtomicBool::new(false));
        let stop = stop_controls.clone();
        let controls_dispatch = callbacks.dispatch.clone();
        let desktop_eye_enabled_at_start = settings.as_ref().map(DesktopEyeSettings::enabled);
        if desktop_eye_enabled_at_start == Some(false) {
            controls_dispatch.stop_legacy_eye_modules();
        }
        let controls = thread::Builder::new()
            .name("sdk-eye-controls".into())
            .spawn(move || {
                let mut next_check = Instant::now() + Duration::from_secs(2);
                while !stop.load(Ordering::Acquire) {
                    if let Some(settings) = &settings {
                        if Instant::now() >= next_check {
                            if !settings.enabled() {
                                controls_dispatch.stop_legacy_eye_modules();
                            }
                            next_check = Instant::now() + Duration::from_secs(2);
                        }
                    }
                    controls_dispatch.refresh_predictors();
                    thread::park_timeout(Duration::from_millis(100));
                }
            })?;
        Ok(Self {
            desktop_eye_enabled_at_start,
            stop_controls,
            controls: Some(controls),
            announcement: Some(announcement),
            master,
            alive,
            callbacks,
        })
    }

    /// The first settings poll of a desktop host, or None for an embedded host.
    pub fn desktop_eye_enabled_at_start(&self) -> Option<bool> {
        self.desktop_eye_enabled_at_start
    }

    pub fn ports(&self) -> (u16, u16) {
        (self.master.port(), self.alive.port())
    }

    pub fn running(&self) -> bool {
        self.master.running() && self.alive.running()
    }

    pub fn shutdown(&mut self) -> io::Result<()> {
        self.announcement.take();
        self.master.stop();
        self.alive.stop();
        // All master workers must finish before tearing down the callback
        // endpoints they can allocate from a concurrent module-info request.
        let master = self.master.join();
        let alive = self.alive.join();
        self.stop_controls.store(true, Ordering::Release);
        if let Some(controls) = self.controls.take() {
            controls.thread().unpark();
            let _ = controls.join();
            self.callbacks.dispatch.retire_predictors();
        }
        master.and(alive).and(self.callbacks.shutdown())
    }
}

impl Drop for SdkHost {
    fn drop(&mut self) {
        let _ = self.shutdown();
    }
}

#[cfg(test)]
mod tests;
