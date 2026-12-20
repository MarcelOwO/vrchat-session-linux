# SRanipal Rust runtime components

This workspace is the staged Rust reimplementation of the Linux tracking
runtime. Implemented components are the legacy and modern lip and eye
expression postprocessors, the camera's eighteen gaze filters with sensitivity
reset/bypass semantics, measurement record conversions, clock arithmetic,
packed-eye/facial preprocessing, CPU numerical operators, owned model loading/execution,
USB/service byte framing and pending-request ownership, typed event/control
codecs, image sampling, owned stereo image pairing with optional arrival expiry,
clock synchronization history/offset selection, USB clock/identity codecs
and local metadata/probe/channel startup state.
The workspace includes standalone facial and wearable eye producers.
`sranipal-host` can serve independent producers, supervise them in live
mode or replay paired eye and facial recordings. The default Python launcher
continues to host both trackers independently of this workspace.
[Standalone SDK host](../docs/RUST-MIGRATION.md#standalone-sdk-host)

- `sranipal-core`: safe numerical code and state ownership; matrix multiplication
  uses pinned `ndarray`/`matrixmultiply` without external BLAS linkage.
- `sranipal-ffi`: bounded C interface and model handles used by the Python runtime.
- `sranipal-model`: standalone offline raw-image/tensor evaluator for both models.
- `sranipal-wire`: standalone offline USB/service capture replayer.
- `include/sranipal_master_wire.h`: master-port context, module lifecycle, property, module information and data polling codecs.
- `include/sranipal_master_transport.h`: loopback listeners, request/reply sockets, liveness probes and SDK port announcements.
- `include/sranipal_file_callback.h` serves a subscriber from published eye and facial frame files.
- `include/sranipal_callback_hub.h`: bounded callback streams for the six hosted SDK modules.
- `include/sranipal_module_registry.h`: shared SDK module lifecycle, PID ownership and revisioned snapshots.
- `include/sranipal_wire.h`: separate framing/request migration ABI.
- `include/sranipal_payload.h`: typed events, source records and image sampling.
- `include/sranipal_control.h`: command/reply and authorization codecs.
- `include/sranipal_images.h`: owned image pairing, freshness and reset lifecycle.
- `include/sranipal_time_sync.h`: clock sample ownership and USB clock codecs.
- `include/sranipal_usb.h`: metadata, descriptor/topology checks and startup state.
- `include/sranipal_numeric.h`: migration ABI, separate from the public SDK.

Build, validation, opt-in instructions and remaining stages are in
[the migration plan](../docs/RUST-MIGRATION.md).
