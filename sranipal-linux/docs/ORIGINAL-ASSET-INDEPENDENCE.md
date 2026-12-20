# Runtime dependencies

Use the [local installer](../MODELS.md) to prepare prediction models. The runtime reads the data without executing the original Windows libraries.

## Current dependency audit

| Component | Original host files required to use it? | Status |
|---|---|---|
| HTC HID control codec/transport | No | Status and keepalive woke the eye unit during the wearable hardware trial. The opt-in desktop power sequence still needs a hardware trial. |
| Offline packet/wearable payload decoding | No | Source-conformant synthetic comparisons |
| Wearable service record conversions | No | Independent Python implementation |
| Per-eye measurement projection | No | Source-checked conversion and composed profile tests |
| Eye/lip numerical expression postprocessors | No | Independent translated code |
| Eye/lip image inference pipelines | Locally supplied model data | Own NumPy evaluator or opt-in Rust-owned graph/model executor; no original executable library |
| Native SDK frame bridge | No vendor binary | Incomplete public API/lifecycle scope |
| Calibration, camera session and combined gaze | No | Linux implements camera sessions, gaze conversion and the calibration presenter. Calibrated angular accuracy against Windows and device state across a cold restart remain open. |
| Source conformance verifier tools | Yes, for comparison only | Optional development tools, not runtime dependencies |
