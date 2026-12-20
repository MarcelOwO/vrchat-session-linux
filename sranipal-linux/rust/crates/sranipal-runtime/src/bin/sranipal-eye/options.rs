use sranipal_runtime::{
    eye_connection::ConnectionOptions,
    eye_device::{setting_directory, CalibrationApi, GenerationConfig},
    eye_startup::CalibrationPolicy,
    eye_supervisor::{RecoveryConfig, RecoveryMode},
    publication::default_directory,
    Error, Result,
};
use sranipal_usb::discovery;
use std::{collections::HashSet, ffi::OsString, io, path::PathBuf, time::Duration};

pub(super) struct Options {
    pub generation: GenerationConfig,
    pub connection: ConnectionOptions,
    pub recovery: RecoveryConfig,
}

fn invalid(message: impl Into<String>) -> Error {
    io::Error::new(io::ErrorKind::InvalidInput, message.into()).into()
}

pub(super) fn parse(
    mut args: impl Iterator<Item = OsString>,
    now_ns: u64,
) -> Result<Option<Options>> {
    let (mut live, mut restore_calibration, mut restore_rate) = (false, false, true);
    let (mut duration, mut frame_dir, mut sysfs_name, mut hub, mut expected_serial) =
        (None, None, None, None, None);
    let (mut eye_images, mut eye_assets) = (false, None);
    let mut connection = ConnectionOptions::default();
    let mut time_sync_attempts = 1;
    let (mut calibration_api, mut no_local_profile) = (false, false);
    let mut recovery = RecoveryConfig::default();
    let mut seen = HashSet::new();
    while let Some(arg) = args.next() {
        let flag = arg
            .into_string()
            .map_err(|_| invalid("invalid option name"))?;
        if !seen.insert(flag.clone()) {
            return Err(invalid(format!("duplicate option {flag}")));
        }
        let mut value = || {
            args.next()
                .filter(|s| !s.is_empty() && !s.as_encoded_bytes().starts_with(b"-"))
                .ok_or_else(|| invalid(format!("{flag} requires a value")))
        };
        let mut text = || {
            value()?
                .into_string()
                .map_err(|_| invalid(format!("{flag} requires text")))
        };
        match flag.as_str() {
            "--help" | "-h" => return Ok(None),
            "--live" => live = true,
            "--eye-images" => eye_images = true,
            "--assets" => eye_assets = Some(PathBuf::from(value()?)),
            "--restore-calibration" => restore_calibration = true,
            "--calibration-api" => calibration_api = true,
            "--calibration-no-local-profile" => no_local_profile = true,
            "--ignore-saved-frequency" => restore_rate = false,
            "--duration" | "--device-wait" | "--reconnect-interval" => {
                let seconds = text()?
                    .parse()
                    .map_err(|_| invalid(format!("invalid {flag}")))?;
                let time = Duration::try_from_secs_f64(seconds)
                    .map_err(|_| invalid(format!("invalid {flag}")))?;
                if time.is_zero()
                    || u64::try_from(time.as_nanos())
                        .ok()
                        .and_then(|d| now_ns.checked_add(d))
                        .is_none()
                {
                    return Err(invalid(format!("{flag} outside supported range")));
                }
                match flag.as_str() {
                    "--duration" => duration = Some(time),
                    "--device-wait" => connection.device_wait = Some(time),
                    _ => recovery.interval = time,
                }
            }
            "--wake-on-discovery" => connection.wake_on_discovery = true,
            "--time-sync-attempts" => {
                time_sync_attempts = text()?
                    .parse()
                    .map_err(|_| invalid("invalid time-sync attempt count"))?;
            }
            "--reconnect" | "--reconnect-after-streaming" => {
                if recovery.mode != RecoveryMode::Once {
                    return Err(invalid("choose one reconnect mode"));
                }
                recovery.mode = if flag == "--reconnect" {
                    RecoveryMode::Explicit
                } else {
                    RecoveryMode::AfterStreaming
                };
            }
            "--reconnect-attempts" => {
                recovery.max_retries = text()?
                    .parse()
                    .map_err(|_| invalid("invalid reconnect attempt count"))?;
            }
            "--frame-dir" => frame_dir = Some(value()?.into()),
            "--expected-unit-serial" => expected_serial = Some(text()?),
            "--sysfs-name" | "--hub" => {
                let port = text()?;
                if !discovery::valid_hub(&port) {
                    return Err(invalid(format!("{flag} requires a USB port name")));
                }
                if flag == "--sysfs-name" {
                    sysfs_name = Some(port);
                } else {
                    hub = Some(port);
                }
            }
            _ => return Err(invalid(format!("unknown option {flag}"))),
        }
    }
    if !live {
        return Err(invalid("use --live to start eye tracking, or --help"));
    }
    if eye_images != eye_assets.is_some() {
        return Err(invalid("use --eye-images and --assets DIR together"));
    }
    let frequency_dir = restore_rate
        .then(|| setting_directory(None, "frequency"))
        .transpose()?;
    let mut config = GenerationConfig::wearable(
        match frame_dir {
            Some(dir) => dir,
            None => default_directory()?,
        },
        PathBuf::from("/sys"),
        now_ns,
        frequency_dir,
    )?;
    config.duration = duration;
    config.eye_image_assets = eye_assets;
    config.set_time_sync_attempts(time_sync_attempts)?;
    if no_local_profile && (!calibration_api || restore_calibration) {
        return Err(invalid("--calibration-no-local-profile requires --calibration-api and conflicts with --restore-calibration"));
    }
    if calibration_api {
        config.calibration_api = if no_local_profile {
            CalibrationApi::NoLocalProfile
        } else {
            CalibrationApi::Local(setting_directory(None, "calibration")?)
        };
    }
    config.acquisition.sysfs_name = sysfs_name;
    config.acquisition.hub = hub;
    config.acquisition.startup.expected_serial = expected_serial;
    if restore_calibration {
        config.acquisition.calibration =
            CalibrationPolicy::SavedProfile(setting_directory(None, "calibration")?);
    }
    recovery.validate(&config)?;
    if connection.wake_on_discovery
        && (connection.device_wait.is_none() || recovery.mode == RecoveryMode::Explicit)
    {
        return Err(invalid("--wake-on-discovery requires --device-wait; use --reconnect-after-streaming for recovery"));
    }
    Ok(Some(Options {
        generation: config,
        connection,
        recovery,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;
    fn options(values: &[&str]) -> Result<Option<Options>> {
        parse(values.iter().map(OsString::from), 1_000_000)
    }
    #[test]
    fn help_and_invalid_arguments_do_not_start_a_generation() {
        assert!(options(&["--help"]).unwrap().is_none());
        for args in [
            &[][..],
            &["--frame-dir", "dir"],
            &["--live", "--live"],
            &["--live", "--duration", "0"],
            &["--live", "--duration", "nan"],
            &["--live", "--sysfs-name", "/dev/bus/usb/001/042"],
            &["--live", "--hub", "2-0"],
            &["--live", "--expected-unit-serial"],
            &["--live", "--frame-dir", "--restore-calibration"],
            &[
                "--live",
                "--expected-unit-serial",
                "--ignore-saved-frequency",
            ],
            &["--live", "--duration", "-h"],
            &["--live", "--device-wait", "0"],
            &["--live", "--reconnect-interval", "inf"],
            &["--live", "--reconnect-attempts", "-1"],
            &["--live", "--eye-images"],
            &["--live", "--assets", "model root"],
            &["--live", "--eye-images", "--assets"],
            &["--live", "--time-sync-attempts", "0"],
            &["--live", "--time-sync-attempts", "1000"],
            &["--live", "--calibration-no-local-profile"],
            &[
                "--live",
                "--calibration-api",
                "--restore-calibration",
                "--calibration-no-local-profile",
            ],
            &["--live", "--reconnect"],
            &["--live", "--reconnect-after-streaming", "--reconnect"],
            &["--live", "--wake-on-discovery"],
            &[
                "--live",
                "--device-wait",
                "1",
                "--wake-on-discovery",
                "--reconnect",
                "--sysfs-name",
                "2-3.4",
                "--expected-unit-serial",
                "unit",
            ],
        ] {
            assert!(options(args).is_err(), "{args:?}");
        }
    }

    #[test]
    fn stereo_eye_assets_reach_the_generation() {
        let config = options(&["--live", "--eye-images", "--assets", "model root"])
            .unwrap()
            .unwrap()
            .generation;
        assert_eq!(config.eye_image_assets, Some(PathBuf::from("model root")));
    }

    #[test]
    fn selected_topology_serial_and_storage_policies_reach_the_owner() {
        let config = options(&[
            "--live",
            "--duration",
            "1.5",
            "--frame-dir",
            "frames",
            "--expected-unit-serial",
            "unit",
            "--hub",
            "1-2",
            "--sysfs-name",
            "1-2.7",
            "--ignore-saved-frequency",
            "--device-wait",
            "10",
            "--wake-on-discovery",
            "--reconnect-after-streaming",
            "--reconnect-attempts",
            "3",
            "--reconnect-interval",
            "0.25",
        ])
        .unwrap()
        .unwrap();
        assert_eq!(config.connection.device_wait, Some(Duration::from_secs(10)));
        assert!(config.connection.wake_on_discovery);
        assert_eq!(config.recovery.mode, RecoveryMode::AfterStreaming);
        assert_eq!(config.recovery.max_retries, 3);
        assert_eq!(config.recovery.interval, Duration::from_millis(250));
        let config = config.generation;
        assert!(config.eye_image_assets.is_none());
        assert_eq!(config.duration, Some(Duration::from_millis(1500)));
        assert_eq!(config.frame_dir, PathBuf::from("frames"));
        assert_eq!(config.acquisition.hub.as_deref(), Some("1-2"));
        assert_eq!(config.acquisition.sysfs_name.as_deref(), Some("1-2.7"));
        assert_eq!(
            config.acquisition.startup.expected_serial.as_deref(),
            Some("unit")
        );
        assert!(config.acquisition.startup.wearable_fields.is_empty());
        assert!(config.acquisition.frequency_dir.is_none());
        assert!(matches!(
            config.acquisition.calibration,
            CalibrationPolicy::Off
        ));
    }
}
