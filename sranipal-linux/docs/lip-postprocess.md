# Lip-v2 postprocessing and packed-image pipeline

The numerical postprocessor in the supplied **LPredictionModule.dll** is now
translated into `src/sranipal_linux/lip_postprocess.py`. The separate
`lip_tracker.py` pipeline connects the identified original model, recovered
packed-image preprocessing, stateful postprocessing and the 60-float native
SDK frame layout. **No lower-face camera has been acquired or tested.**

## Source scope

DLL SHA-256:
`efd0df3462d76824f4cea61c40fd727d9ba137b1f62eec2219183c3cccf68b1f`.
Preferred PE base: `0x180000000`.

- Numerical initialization: VA `0x180006e2c..0x180007091`.
- Numerical kernel: VA `0x180007390..0x180007d4e`.
- Caller zeroes a newly allocated **60-float** destination at
  `0x180007e90..0x180007ea0`, calls the kernel at `0x180007eba`, and copies all
  60 floats at `0x180007ebf..0x180007ed3`. A first translation that retained its
  output buffer across frames would differ from this observed caller behavior.

The translated routine retains source memory offsets for explicit comparison.
It includes the presence/absence state machine, warm-up, adaptive neutral
baselines, running maxima, tongue remapping, per-channel scalar filtering and
final tongue cross-products. It does not reinterpret 30 raw model numbers as
60 SDK values.

## Recovered behavior

Raw output0 is compared as float32 promoted to double against **0.4**. On the
initial all-zero state, 25 consecutive present frames produce zero output;
the 26th advances the numerical output path. A transition back from absence
has a different initial counter increment, preserved by the translation.
The fresh caller destination remains zero during warm-up rather than holding
old public weights. After prolonged absence, output37 receives the raw presence
value and selected calibration/filter histories reset.

Four baseline samples come from raw outputs1,5,6,2. After the presence counter
exceeds150, the baseline update is considered every13 eligible frames. Its
source comparisons and float32 arithmetic are preserved. The numerical kernel
splits centered values, copies other outputs, updates running maxima, applies
index-specific normalization, then performs tongue heuristics and a 33-channel
filter. Some tongue expressions are combined after that filter. Values are
not clipped or reordered beyond the original operations.

The VRCFaceTracking SDK names the first37 slots (0–36) as lip-v2 shapes. The
kernel also writes other slots; the caller copies all60. The pipeline preserves
all60 values, including zero/reserved slots, instead of inventing meanings for
the unused range. Frame sequence and millisecond timestamp are supplied by the
capture caller and carried unchanged as signed32-bit fields.

## Independent instruction comparison

`tools/lip_oracle.py` uses Unicorn to emulate only the identified original
numerical initialization and kernel slices. It verifies the DLL's exact hash,
maps private memory, rejects execution outside those slices, and imposes
instruction/time limits. It does not run DllMain, the Windows loader, imports,
allocators, camera code, firmware, or an operating-system runtime. It stops
before the kernel's vector destructor. **This does emulate original vendor
instructions**, distinct from the earlier static-only inspection.

Across **4,540 synthetic frames**, all60 output float bit patterns and the
numerical object state from offset0x90 through0x310 matched exactly. The
trajectories cover randomized calibration/reacquisition, presence-threshold
boundaries, targeted mouth/tongue transitions and extended nonnegative
amplitudes. Full hashes and case counts are in
`evidence/lip-postprocess-conformance.json`. Finite cases do not prove every
possible input or real-world accuracy.

Reproduce from the project directory with the optional `oracle` dependencies:

```sh
PYTHONPATH=src python3 tools/verify_lip_postprocess.py \
  --dll /path/to/private/SourceDir/SRanipal/LPredictionModule.dll \
  --output /path/to/new-conformance.json
```

No original DLL or weights are distributed here. The development dependency
is Unicorn2.1.4; it is needed for verification, not for the production pipeline.

## Processing a packed camera frame

```python
from sranipal_linux.lip_tracker import LipTracker

tracker = LipTracker("/path/to/private/SourceDir/SRanipal")
sdk_frame = tracker.process_image(
    packed_grayscale_image,       # uint8, shape (400, 800)
    frame_sequence=capture_sequence,
    timestamp_ms=capture_timestamp_ms,
)
```

The tracker pins both original model hashes. It applies medianBlur5 on the
packed byte image, takes the two400×400 spatial crops, merges/resizes with
cubic interpolation to100×100, normalizes to float32 NCHW, runs the model and
postprocessor, and returns a typed `LipWire`. One instance represents one
sequential stream. `frames.publish(sdk_frame)` can hand a caller-validated frame
to the experimental native library; the processing method does not publish
automatically or claim that its input came from a working camera.

The v1, v2 and dual trackers restore their numerical histories and output
buffers if postprocessing or SDK frame validation fails. This prevents a
rejected frame from contaminating the next call. Publication remains separate:
once processing succeeds, an external publication failure does not roll back
the accepted frame's history.

Tests cover the exact model on a synthetic blank packed image, numerical
state-machine transitions, malformed inputs, and a synthetic postprocessed
pose reaching the native `GetLipData_v2` getter with all60 values preserved.
These verify software integration, not physical face tracking or the full
running VRCFaceTracking application.

The experimental `sranipal-linux-lip-service` launcher connects camera discovery,
capture, processing and SDK-frame publication for lip API v1, v2, or both.
The optional direct V4L2 backend requests 400x400 YUYV and single-plane mmap
streaming, requires progressive frames at negotiation and dequeue, removes
negotiated row padding, and bounds the frame wait with a poll deadline. A
driver returning interlaced or single-field buffers is rejected rather than
passing those images to inference as complete frames. Its ABI matches local Linux headers and a simulated driver tests
negotiation, frame integrity, timeout and cleanup. Real-device support, driver
ioctl latency and frame timing remain unverified; OpenCV remains the default.
The direct backend retains the V4L2 buffer sequence and timestamp source as
diagnostic metadata. The `--capture-backend v4l2` and `--timestamp v4l2-monotonic`
options use the driver's timestamp only when the buffer declares
the monotonic clock; unknown or invalid clock values fail instead of silently
falling back. The default `host-monotonic` mode uses capture-completion time.
Both timestamps wrap to signed SDK milliseconds, and neither timing policy is
yet verified against the Windows runtime or physical camera.
If the camera may appear after the launcher starts, use `--device-wait SECONDS`.
During this initial wait the service repeats discovery with its configured
USB ID, camera ID and node selection. It opens capture only after selection
succeeds. An ambiguous selection or permission error is reported immediately.
The facial systemd user unit allows ten seconds for initial enumeration.
On the verified 0bb4:0321 accessory the supplied unit applies the 11 reference
sensor writes and queries the current packing mode before configuring V4L2.
It starts the V4L2 stream before the vendor Start exchange. After a successful
open, reconnecting the same accessory repeats initialization and reads its new
packing mode. An interrupted sensor setup returns an error to the launcher.
After selection, it waits for the original camera to return on disconnect.
The host retains its SDK endpoints during the outage. Existing clients can
read fresh data when capture reopens, including on a different video node.
A permission denial while reopening ends the service and reports the error.
Capture duration starts after startup, separately from this discovery timeout.
With `--reconnect`, a camera that disappears between selection and the first
open can return on a different video node. Startup retries when the OS reports
device removal or the direct V4L2 identity check detects a reassigned node.
The reassigned node is closed before configuring a stream. A rejected format or failed packing query ends startup.
A V4L2 frame-wait timeout leaves the capture stream, predictor history and SDK
counter intact. With reconnect disabled the service can resume on the same
descriptor after multiple timeouts. After 500 ms the SDK reports DATA_NOT_FOUND
until a fresh frame is published. With reconnect enabled the launcher reopens
the selected camera after the second consecutive timeout. A successful read
resets the streak. Diagnostics report both total and consecutive timeouts.
In the Windows camera Process, failed reads in either packing mode reach RVA
0x33fa, which increments the failure counter and returns without advancing
the SDK sequence. A successful read resets the counter at 0x3409 or 0x34ea.
The Linux reconnect threshold is a service policy.
An explicit driver disconnect still closes the runtime on the first error. Each retry matches the original sysfs interface, USB ID, camera
name and any recorded serial and video index. If several nodes still match,
read-only capability and format probes can distinguish capture from metadata.
When several matching nodes pass those probes, the Python and standalone Rust
services rescan within the reconnect budget. Capture resumes once exactly one
eligible node remains.
Without a serial, a replacement on the same port can be indistinguishable.
Inference and publication errors end the run. Replacing the capture restarts
its frame number at one and preserves both lip predictors' histories.
These paths have been tested with simulated
cameras. Timing and behavior on physical reconnect remain unverified.
Dual mode runs one model inference per capture with separate v1 and v2
postprocessing histories. It publishes the two frame files sequentially,
not as an atomic pair, so a publication failure can leave one newer file.
It requires an explicit video node, camera packing mode and timestamp
policy. `host-monotonic` uses the time recorded after a camera read completes,
wrapped to signed 32-bit milliseconds; it is not a verified vendor timestamp.
The launcher loads model assets before opening the camera and closes capture
on failure or exit. A camera read may block, so the duration limit and
interruption are not guaranteed to stop it promptly. This path has only been
exercised with simulated capture and has not been validated on a facial tracker.

With `--runtime-ports` or `--preview`, the launcher also publishes the selected 800×400 packed
grayscale camera image alongside each lip frame. A native `GetLipData` or
`GetLipData_v2` caller with a non-null image pointer receives 320,000 bytes
from that same published frame; the caller must provide a buffer of at least
that size. A null pointer skips the copy. Image-free transport frames remain
supported for weights-only reads. The v2 dimensions
match the supplied managed SDK; the v1 preview and camera packing have not
been verified on hardware. The dual-version frame files are published
independently, although each file contains its own matching image.
The patched VRCFaceTracking module uses the Linux extension
`SRanipalLinux_GetLipFrameWithPreview` to read v2 weights and optional pixels
from a single published file. The returned image flag identifies weights-only
frames, including when successive publications reuse a sequence and timestamp.
The module disables its facial preview on those frames and continues updating
mouth expressions.
The host advertises the prediction modules selected by `--version`. Both
reference getters request output field 1 when the caller supplies an image
pointer (SRanipal.dll RVAs 0x8fed and 0x90ed).

For callers using the hosted SDK, requesting a preview makes the image part
of the same getter operation as the facial weights. Both shipped Windows SDK
builds and the Linux SDK returned error 13 when that image was missing, when
the whole frame was missing, and when its timestamp was two seconds old.
The metadata, weights, image pointer and all 320,000 caller-owned image bytes
retained their previous contents. A fresh publication restored both getters.
Both returned -2 after release and resumed after initialization. The standalone
Linux file reader can also deliver fresh weights from a weights-only producer
when the caller supplies an image buffer. That buffer retains its contents.
Caller-buffer comparison

The original camera initializer constructs a zero-filled 64-byte command
buffer with the first eight bytes `a2 60 04 01 80 18 11 14`, passes it to a
helper, then selects the half-swap path from byte 8 when byte 3 is 1; all
other byte-3 values select the direct path. `packing_mode_from_command_buffer`
implements that selection and matches isolated original instructions for all
65,536 combinations of those two bytes; see
`evidence/lip-camera-mode-conformance.json`. This does not establish a
successful device response: the original buffer starts at zero and the
initializer does not validate the helper's return before selecting a mode.
The transport, device effects and actual hardware format remain unverified,
so the launcher still requires an explicit packing choice.

The initializer's mode helper wraps that command as a one-byte read request.
`build_camera_mode_request` reproduces the zero-filled report and the
source's first 13 bytes, including the `0x51` operation and `0x90 0x01`
fragment flags and length. The isolated assembly matched 256 varied positive
chunk and report lengths; see `evidence/lip-mode-request-conformance.json`.
The Windows property transport, its response framing, and actual device
effects remain unverified. This builder performs no I/O.
On the successful `0x56` response path, the helper removes the first byte,
and the mode helper copies byte 16 of that result to command byte 8.
`packing_mode_from_query_response` extracts the corresponding raw response
byte 17. All 256 values match the isolated copy path with a modeled successful
helper; it rejects short responses or a missing marker. This does not verify
the Windows transport, actual response size, or hardware behavior.

`lip_camera_exchange` now reproduces the outer property-call retry, response
marker and buffer-copy behavior using injected lower-level helpers. A modeled
mode query distinguishes the original's computed mode from a result whose
write, read, and marker all succeeded. One hundred synthetic exchange traces
matched the original outer instructions; see
`evidence/lip-property-exchange-conformance.json`. The lower-level Windows
helpers, camera identity, Linux transport, and device effects are not validated.
Nothing in this adapter opens a device or runs automatically.

The two nested Windows property helpers are also modeled: the descriptor has
property-set GUID `2ccb0bda-6331-4fdb-850e-79054dbd5671`, property ID 2,
the selected node ID, and separate GET/SET flags. Each helper makes up to 12
attempts with 1 ms between failures. The model matched 200 isolated original
helper runs with a mocked COM method and sleep; unspecified stack padding was
not compared. See `evidence/lip-property-call-conformance.json`.
`query_camera_packing_with_property_operation` joins these helpers to the
outer query using an injected operation. Windows property-to-Linux control
mapping, report sizing and live hardware acceptance remain unknown.
The complete request builder, both nested retry layers, and mode selection
were also compared as a composed query against the isolated original call
chain for 36 simulated traces; see
`evidence/lip-full-mode-query-conformance.json`. The original COM method,
allocation, memory helpers, and sleeps were modeled for this comparison.

## Remaining requirements

The facial runtime now maintains its own SDK frame counter, initialized to zero
and incremented before publication, rather than copying the Linux capture
backend's counter. This gives first SDK frame 1 and signed 32-bit wrap, matching
the original camera metadata stores across 1,003 isolated comparisons; see
`evidence/lip-metadata-conformance.json`. Capture sequence remains diagnostic
metadata. The original also copies its CRT `clock()` result to the timestamp;
Linux timestamp choices remain explicit because its Windows epoch is not yet
reproduced. A new runtime after reconnect restarts the SDK counter.

`lip_uvc` provides an explicit Linux transport for the recovered property.
USB descriptors are parsed offline to find the original property-set GUID and
control 2 on a VideoControl extension unit; ambiguous matches are rejected.
The backend borrows a caller-selected video FD, queries control length and
GET/SET support, then maps property calls to UVC GET_CUR/SET_CUR. Construction
performs no I/O. Queries require explicit selection by the caller.

Microsoft documents that extension property IDs correspond to UVC control
IDs in [its device requirements](https://learn.microsoft.com/en-us/windows-hardware/drivers/stream/device-requirements-for-usb-video-class-extension-units).
The Linux [UVC interface documentation](https://www.kernel.org/doc/html/latest/userspace-api/media/drivers/uvcvideo.html)
defines the query ioctl and GET_LEN/GET_INFO negotiation. The ioctl layout and
number match the locally compiled kernel headers; see `evidence/lip-uvc-abi.json`.
Simulated-driver tests connect descriptor selection through the original mode
query to its response. Physical camera descriptor matching, control support,
device effects and Windows-equivalent behavior remain unverified. Linux ioctl
errors propagate without automatic retry or guessed Windows HRESULT mapping.

The launcher accepts `--capture-backend v4l2 --packing query-uvc` to perform
the recovered mode query before starting video streaming. When sensor setup
is selected, Linux configures the sensor first, then reads the camera mode,
then enables the stream. In the reference camera startup these calls appear
at RVAs 0x2c20 (sensor setup), 0x2c8c (mode request) and 0x2cef (camera
open). A query-only launch reads the mode before setting the V4L2 format.
The opened character device's sysfs interface and USB ID must match discovery
before descriptor selection or control I/O. Its serial and video index must
also match when discovery supplied them. The resulting mode is used
for frame packing and previews. An unsuccessful query closes capture and is
not classified as a retryable camera-open failure. Reconnection after a later
capture failure performs a fresh explicit query. Simulated tests cover this
lifecycle; actual camera behavior remains unverified.

- Confirm and acquire the separate lower-face camera; headset eye cameras
  alone cannot supply its packed image input.
- Validate sensor packing/orientation and timing on actual frames.
- Compare model inference numerically against the vendor model runtime on
  identical images. Matching the postprocessing kernel does not establish
  inference parity.
- Verify real-user expressions, sustained latency and the running VRCFT module.
- Finish the distinct eye postprocessor and calibrated Tobii gaze path.

The facial launcher defaults to automatic camera selection. It queries each
candidate's V4L2 capture and streaming capabilities read-only, starting with
the preferred HTC devices. This excludes metadata-only nodes on a tracker.
It then uses VIDIOC_TRY_FMT on the read-only descriptor to check for
progressive 400×400 YUYV. Nodes that substitute a different format are
excluded. Within a priority group, confirmed nodes take precedence over
drivers without TRY_FMT. If several candidates still match, select the
node explicitly with --node /dev/videoN. Capture checks the negotiated
format again after opening the selected node.
After a disconnect, selection checks the original USB interface path, name,
and USB ID. When sysfs supplies them, the USB serial and video index must
also match before a renumbered node is reopened.

In LCameraModule.dll the format adjustment at RVA 0x1706–0x1726 updates the
width and height in the current DirectShow video format and passes it to
SetFormat. This path preserves the existing frame interval. Linux also leaves
the rate under driver control. Facial diagnostics report camera_reported_fps
from V4L2 G_PARM or OpenCV's FPS property, when available, and
host_capture_interval_ns between successive camera reads. Host arrival timing
includes scheduling and processing delays.

In dual SDK mode, both postprocessors consume one prediction from the same
capture. The preview and inference paths now share the immutable packed
pixels. Native order uses the original capture bytes. Half-swap order is
computed once per capture. In a 32-frame synthetic comparison covering both
orders, both SDK records matched the independent Linux v1 and v2 paths byte
for byte, including their separate prediction histories.

The Windows sample callback copies an arriving image into one 320,000-byte
buffer and wakes the waiting reader. Both camera packing modes read that
buffer. See `evidence/lip-camera-layout.json` for the checked instructions
in LCameraModule.dll. Direct V4L2 capture selects the newest complete buffer
available in one batch, bounded by the negotiated buffer count. The v1 and
v2 postprocessors consume one inference on that image. Driver sequence gaps,
damaged frames and complete frames superseded in the queue have separate
counters. Actual frame age and tracking accuracy need a headset measurement.

When V4L2 flags a dequeued frame with `V4L2_BUF_FLAG_ERROR`, the capture
backend requeues that buffer and waits for a valid frame within the same
deadline. Only accepted frames advance the SDK sequence and expression
history. Facial diagnostics expose the cumulative `damaged_frames` count
for the current V4L2 capture instance. Other backends report null when the
count is unavailable. [Linux V4L2 buffer flags](https://docs.kernel.org/userspace-api/media/v4l/buffer.html#buffer-flags)

The v2 live JSON readout exposes the 37 named SRanipal channels under
`expressions`, using the `LipShape_v2` names from the inspected consumer SDK.
For example, `expressions.JawOpen` reads slot 3 and `expressions.TongueUpLeftMorph`
reads slot 34. The `weights` array still contains all 60 floats, including
the SDK slots without public expression names. Python callers can index
a v2 frame with `LipShapeV2` from `sranipal_linux.lip_shapes`.

### Configured facial sensor release

The Stop path in `LCameraModule.dll` sends stream-off at RVA 0x3361. Release
closes the capture graph at 0x2f2a, calls the sensor helper at 0x2f38, then
sends a final stream-off at 0x2f8a. The helper builds a one-byte zero write
to sensor register 0. In the configured Linux path the corresponding order
is vendor Stop, V4L2 STREAMOFF, buffer cleanup, register 0, final stream-off,
and descriptor close. The same descriptor identifies the accessory throughout.

The reference property helper tests the leading 0x56 marker at RVA 0x4c00.
Start, Stop and Release discard its stream-switch result after the bounded
read loop. Linux records the marker and read count when the enable transfer
succeeds. A complete V4L2 buffer establishes video delivery. The register
and packing operations retain their separate checks. Linux surfaces an
actual ioctl failure and attempts the remaining release actions on cleanup.
In a physical configured trial, the switch returned 0x55 after one write
and twelve reads, followed by 738 usable SDK frames and a clean shutdown.
Physical facial trial

The sensor conformance report records
byte-for-byte comparisons for both 64- and 384-byte reports from the original
setup and release instructions. The [hardware trial](first-hardware-test.md)
still needs to establish the accessory's replies and live expression output.

An offline reacquisition trial compared both public lip getters on 185
consecutive frames. The original model kernels and prediction instructions
processed three generated camera images. Their outputs went to the Windows
SDKs under Wine through a Linux host. The rebuilt Linux SDK read the Python
tracker's independent outputs. All 27 v1 and 60 v2 weights agreed within
0.00000102 on every frame for Windows SDK 1.3.0.8 and 1.3.2.0. After two
intervals of low face presence, both expression gates reopened on frames 99
and 172. Physical reacquisition timing remains unmeasured.
SDK reacquisition comparison
