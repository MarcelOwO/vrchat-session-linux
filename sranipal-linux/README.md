# SRanipal tracking on Linux

This experimental runtime streams VIVE Pro Eye gaze and eyelid data and VIVE Facial Tracker expressions to a local SDK host. The VRCFaceTracking module connects to that host and publishes eye and mouth updates independently. The [desktop launcher](../README.md) runs the Rust facial producer, Rust eye predictor and Rust SDK host with Python supervising the devices.

## Getting started

1. Run `./build-tracking.sh` from the repository root.
2. Follow [model setup](MODELS.md) to install your own SRanipal 1.3.1.1 graphs and weights.
3. Build and install the [VRCFaceTracking bridge](patches/README.md).
4. With your VR runtime active, run `.venv/bin/sranipal-linux-dashboard` from this directory. Review the eye tracking prompt, opt in if desired, and calibrate.

For a standalone run with the same options as the desktop app, run `../launcher/start-rust-face-tracking`. Stop with Ctrl+C. For the Python path, run `./start-tracking` for wearable gaze and blinks, or `./start-tracking --eye-images` for camera-based eyelids. Add `--allow-wearable-fallback` to keep gaze and blinks when the headset denies image access. Run `./start-tracking --help` for the other backends.

`.venv/bin/sranipal-linux-health` reports the latest producer and SDK states without opening cameras. Enable `--facial-diagnostics` for facial status and `--rust-eye-prediction` or `--eye-images` for eye diagnostics. The desktop launcher requests these automatically. A fresh frame does not establish gaze accuracy. Test calibration and motion on your own rig.

## Source layout

| Directory | Contents |
| --- | --- |
| [src/sranipal_linux](src/sranipal_linux) | Python services, USB and HID handling, calibration, diagnostics, expression processing, inference and SDK transport |
| [rust](rust) | Rust model evaluator, predictors, protocol codecs, device I/O, native producers, FFI and host |
| [native](native) | C SDK shim, public headers and optional OpenXR calibration overlay |
| [patches](patches) | Linux C# integration changes, module manifest and build instructions |
| [tools](tools) | Model provisioning, module packaging, verification and development utilities |
| [tests](tests) | Python, C, Rust interoperability and managed ABI tests |
| [docs](docs) | Engineering notes, hardware procedures and historical compatibility research |

The [hardware guide](docs/first-hardware-test.md) covers individual input checks. The [Rust notes](docs/RUST-MIGRATION.md) document backend selection. Older engineering notes may refer to local evidence filenames and prototype builds. Hardware captures, private research artifacts, installer payloads and build outputs are excluded. The regression fixtures contain synthetic data and expected interface values.

## Verification

Run the following from this directory after building and setting up the models. The suite uses local sockets. Some checks require an OpenVR development header, OpenXR development packages, a simulated Monado runtime or optional Windows reference files.

```sh
cargo test --manifest-path rust/Cargo.toml --locked --workspace --features model-tests
SRANIPAL_TEST_LIBRARY="$PWD/build/native/libSRanipal.so" OPENBLAS_NUM_THREADS=2 \
  .venv/bin/python -m unittest discover -s tests
```

Omit `--features model-tests` to run the default Rust suite without model files. See [model setup](MODELS.md) for private asset paths. SDK consumers can install the C headers and shared library with `cmake --install build/native --prefix "$HOME/.local"`.

## Attribution

The eye protocol implementation adapts code from [ReVision](https://github.com/Blue-Doggo/ReVision) by Blue-Doggo and contributors at commit `05ce5f981a2311473d35f7920238426af80f09a7`. See [COPYING.ReVision](COPYING.ReVision), individual SPDX headers and [protocol notes](docs/eye-usb-protocol.md). The module patch preserves upstream notices. Vendor software and model data remain separate and subject to their own terms.
