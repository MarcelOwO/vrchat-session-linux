# VRChat Session Linux

Start a VIVE Pro Eye session from a tiling-friendly Qt desktop window. The launcher coordinates Lighthouse power, Envision, Monado, Xrizer, WayVR, VRCFaceTracking and VRChat. The [Linux eye and facial tracking runtime](sranipal-linux/README.md) is in this repository.

![VRChat Session Linux desktop overview with startup steps, audio selection and independent eye and mouth status](docs/session.png)

## What happens when you press Start

- The launcher checks for SteamVR and wakes the V2 base stations managed by `lighthouse-manager`. Station control can be disabled.
- Turn on the controllers and trackers you plan to use and confirm in the window. Envision starts and Monado reports its devices. You can set minimum device counts for your own rig.
- The service optionally changes the default output, starts WayVR in OpenXR mode and launches tracking, VRCFaceTracking and VRChat.
- Close and reopen the window to check eye and mouth status or restart the session's WayVR overlay. A systemd user service keeps the session running when the window closes.
- Close VRChat or choose **End session** to stop session-owned apps, check runtime restoration and put the managed stations to sleep. The previous audio output is restored if you have not switched elsewhere.

## Requirements

This is an experimental Linux x86-64 project for a VIVE Pro Eye with a VIVE Facial Tracker. The desktop workflow has been tested on Hyprland with a systemd user session. Envision shutdown uses Hyprland window control where available. Other compositors may need extra setup for clean runtime restoration.

| Part | Required software |
| --- | --- |
| Desktop | Python 3.10+ with PySide6 including QtSvg and QtDBus, Bash, jq, procps-ng, GNU coreutils, util-linux and systemd |
| VR | Envision with profiles enabled, a built Lighthouse profile using Monado and Xrizer, Steam, VRChat and native Linux VRCFaceTracking |
| Tracking | uv, Rust with Cargo, CMake, C compiler, pkg-config, SQLite development files, hidapi, device access for USB, hidraw and V4L2 |
| Bridge | Git, .NET 10 SDK, installed VRCFaceTracking SDK assemblies and the pinned upstream module source |
| Base station control | BlueZ, Python D-Bus bindings and `lighthouse-manager` with managed V2 stations |
| Optional | WayVR, `pactl` for PulseAudio or PipeWire's Pulse server, OpenXR/EGL/OpenGL development files for the calibration overlay, Zenity for the classic prompt |

Make sure the user service can find the executables on its PATH. Run the launcher and installer as your desktop user. SteamVR must stay closed during startup.

## Install

Clone into a persistent directory. The installer generates desktop and service entries from the checkout path.

```sh
git clone https://github.com/MarcelOwO/vrchat-session-linux.git
cd vrchat-session-linux
./build-tracking.sh
```

1. [Install the eye and mouth models](sranipal-linux/MODELS.md) from your own SRanipal 1.3.1.1 installation or installer. The weights and graph files stay outside Git.
2. [Build the bridge and install the ZIP in VRCFaceTracking](sranipal-linux/patches/README.md). The guide includes Steam container options for sharing the frame directory.
3. With the VR runtime active, open `sranipal-linux/.venv/bin/sranipal-linux-dashboard` to review the eye tracking prompt and calibrate. Close your manual VR session before using this launcher.
4. Install the user entries and run a read-only preflight.

```sh
./install.py
./launcher/start-vrchat.sh --check
```

Open **VRChat Session Linux** in your application menu. **SRanipal Rust Face Tracking** starts only the tracking engine. Installation does not start a session, enable tracking consent, change the default output or alter your Steam launch options.

## Configure your own rig

The default configuration reads the managed Lighthouse inventory at startup, imposes no controller or tracker minimum and leaves audio alone. Run `./install.py --help` for optional settings. Re-running the installer preserves settings you do not explicitly change.

| Option | Effect |
| --- | --- |
| `--controllers N` | Require at least N Knuckles or Index controllers in Monado |
| `--trackers N` | Require at least N VIVE trackers in Monado |
| `--stations N` | Require exactly N distinct managed V2 stations before changing power |
| `--discover-stations` | Clear the exact-count check and manage all listed stations |
| `--no-manage-stations` | Skip station discovery, Bluetooth requirements and power commands |
| `--profile ID` | Use an Envision profile ID from `envision --list-profiles` |

For example, use `./install.py --no-manage-stations` if you manage station power yourself. A controller or tracker minimum of zero disables that check. The launcher still waits for Monado to report devices.

Local settings live in `${XDG_CONFIG_HOME:-$HOME/.config}/vrchat-session-linux/`. The installer saves selected options to `rig.json` using the keys `controllers`, `trackers`, `stations`, `manage_stations` and `profile`. Optional absolute paths in this file can override `monado_dir` (prefix), `xrizer_dir` (release directory), `steam_root` (Steam installation) and `legacy_lock` (an existing file another launcher locks). Use absolute paths without shell variables.

**Session audio** lists the available system outputs. Choose a device, then enable **Switch output on session start**. The app saves the output name to local `audio.json`. During a session you can use **Switch now** and **Restore output**. This changes the system default without adjusting the microphone, volume or card profile. Applications pinned to another output may keep using it.

## Diagnostics and testing

The **Diagnostics** tab checks dependencies, Bluetooth and connected Monado devices. It also opens or copies session logs. Logs may contain device addresses and local paths. Inspect them before sharing.

```sh
./launcher/vrchat-sessionctl status
./launcher/start-rust-face-tracking --health
journalctl --user -u vrchat-session-linux.service
QT_QPA_PLATFORMTHEME=basic QT_QPA_PLATFORM=offscreen python3 -m unittest discover -s tests
```

See [tracker tests and source layout](sranipal-linux/README.md) for the Rust, Python and C suites. For headset-specific verification, check a cold start, USB reconnection, audio routing, overlay restart and shutdown on your own rig.

## Remove the desktop integration

End any active session first. Remove `vrchat-session-linux.desktop` and `sranipal-linux-tracking.desktop` from your XDG applications directory, and `vrchat-session-linux.service` from your systemd user configuration. Run `systemctl --user daemon-reload`. These entries are separate from the tracking models, calibration data and user settings.

## Attribution

This is an independent project. The tracking source includes ReVision-derived components with [GPL-3.0 notices](sranipal-linux/COPYING.ReVision). See [tracking attribution](sranipal-linux/README.md#attribution) and the [module patch](sranipal-linux/patches/README.md). Steam applications, the upstream VRCFaceTracking module, vendor runtimes and proprietary model data are separate dependencies.
