# First eye and facial tracking capture

Run these commands in the Linux project directory on the host connected to the powered link box. Use the project Python environment with the image dependencies installed. Inventory can run with the headset connected and the tracking services stopped. Finish any SteamVR firmware update before starting.

```sh
.venv/bin/python tools/headset_test.py
```

To check readiness for both trials in one command, run the preflight as the user who will run tracking.

```sh
.venv/bin/python tools/headset_test.py --preflight
```

It rehearses both models offline, checks the Tobii node and its permissions, and uses read-only V4L2 capability and trial-format queries on matching facial accessory candidates. The facial trial requires the driver to confirm the requested capture format through V4L2 TRY_FMT. A driver that cannot answer this probe is ineligible for this first test. Preflight starts no stream and sends no Tobii command. Exit 0 means the rehearsal passed and both targets were selectable. It cannot verify USB session negotiation or tracking quality. If only one target is available, the report identifies it and its individual trial can be run separately.

Before a trial that reads eye data through the hosted SDK or VRCFaceTracking,
run `.venv/bin/sranipal-linux-dashboard` with the VR runtime running. Select
**Use eye tracking**, check the box, and choose **Later** to enable the eye
camera. A new profile starts disabled. This setting is shared across tracking
sessions. [Eye tracking settings](runtime-session-and-calibration.md#eye-tracking-settings-and-calibration-dashboard)

To test the experimental desktop eye-power sequence, stop the running eye
producer, wear the headset and look left, right and straight ahead during the
15-second trial. This trial uses the HTC control interface to wake the tracker
and starts a temporary local SDK host.

```sh
.venv/bin/python tools/headset_test.py --run eye --desktop-eye-power
```

`desktop_eye_power.outcomes` reports completed attempts, successes and the
last result separately for startup, discovery and periodic polling. A pass
requires a successful startup, successful discovery (which can take retries),
and at least one successful periodic exchange observed while streaming. Any
completed periodic failure fails the trial. It also requires multiple wearable
events and fresh SDK frames with moving gaze from both eyes. The ordinary
`--eye-keepalive` trial uses a separate HID protocol sequence.

An eye result with `target_available: false` and `keepalive_trial_available: true`
means that the Tobii USB target is unavailable for direct acquisition but the
HTC status interface is accessible. You can run the eye trial with
`--eye-keepalive` from that state. Preflight only checks the HTC interface's
descriptor and node permissions. The live trial performs the wake exchange.

To check the software before opening either device, run the offline rehearsal.

```sh
.venv/bin/python tools/headset_test.py --offline
```

It processes synthetic packed images with the packaged eye and lip models, publishes Eye v2, Lip v1 and Lip v2 frames to a temporary directory and checks that each frame reads back byte-for-byte. It skips USB discovery. A pass verifies local inference and frame transport; live camera input and gaze measurements require the trials below.

For continuous tracking, `./start-tracking` and `./start-tracking --rust-facial`
wait for the facial accessory if it is unplugged at startup. Connect it later
in the same session or press Ctrl+C to stop waiting. The installed facial
service uses the same policy. When starting a producer directly, add
`--wait-for-first-camera` for this behavior. An explicit `--duration` then
includes the initial wait. The headset trials retain their bounded discovery
and capture windows.

The default inventory command inspects sysfs and device-node permissions.
Its `usb_devices` list includes HTC and Tobii devices even before Linux
exposes a hidraw or video node. For example, a `0bb4:0321` entry with no
facial candidate means USB enumeration succeeded but discovery has not found
a facial capture node. If sysfs lists the camera and its video nodes but the device paths are absent
under `/dev`, rerun preflight in the login session on the headset host. A sandbox
can see USB enumeration while exposing a different set of device nodes.
The interface list shows the kernel driver name when
available, and `authorized` is the USB authorization value read from sysfs.
An unbound interface alone does not establish a fault, particularly for the
Tobii device accessed directly through usbfs. Inventory reports HTC control
HID candidates, the Tobii USB node and facial-camera candidates. If the Tobii
list is empty, the eye trial with keepalive can start from an accessible HTC
status HID and wait for Tobii to enumerate.

**Optional headset-control check.** If inventory shows one readable HTC node with
`status_usage_matched: true`, you can check whether the headset is already
sending eye-control status reports, even when the Tobii USB device is absent.

```sh
.venv/bin/python tools/headset_test.py --run hid
```

This opens the matching node read-only, rechecks its USB identity and the
FF00:0001 application collection on the opened descriptor, and listens for
up to two seconds. Exit 0 means a complete status report arrived, exit 2
means none arrived during the window, and exit 1 indicates a selection,
open or read error. This stage sends no feature reports. Receiving status
alone does not establish camera readiness.

If the passive window expires with zero reports, an optional second trial
sends one HTC eye-control status request to the verified interface. It
listens for two seconds without sending keepalive responses and reports
whether the Tobii USB device was visible before and after the check.

```sh
.venv/bin/python tools/headset_test.py --run hid --request-eye-status
```

**Eye.** Wear the headset and look left, right, then straight ahead several times during the 15-second window.

```sh
.venv/bin/python tools/headset_test.py --run eye
```

To test eyelid output during the same capture, add `--check-blinks`. Look
left and right, then slowly close and reopen both eyes several times. The
trial counts a cycle for each eye when SDK openness goes from at least 0.7
to at most 0.3 and back to at least 0.7. The SDK openness validity bit must
be set throughout. Invalid samples and observation gaps over 500 ms break
a sequence. These thresholds are Linux test criteria. Each eye must complete
a cycle in addition to passing the usual gaze and camera checks.
`expressions_by_eye` reports the valid openness range and the sampled
wide, squeeze and frown spans. The three expression fields have no separate
SDK validity flags. Their spans alone cannot establish expression accuracy.

To check gradual eyelids during an existing VR session, leave your tracking
launcher and VR applications running and use a second terminal in the project:

```sh
.venv/bin/python tools/headset_test.py --observe-eyelids
```

Hold both eyes half open for one second, fully close them, then reopen them.
The 15-second check reads the published Eye v2 frames. It can run alongside
the Python or Rust producer. `last_source` identifies the observed stream;
`camera` supports the held half-open check. `longest_binocular_intermediate_ms`
measures how long both eyes simultaneously reported valid openness between
0.3 and 0.7. A pass requires at least 500 ms, a complete blink on both sides,
and a fresh camera frame at the last poll. A producer restart or loss of the
stream starts a new observation segment. `samples_by_source` covers the whole
trial and the gesture measurements describe the last segment. To check a
directed wink too, add `--check-winks left` or `--check-winks right` and wink
only the named eye after the bilateral gestures. This measures the data
available to consumers on the Linux host. The module trial below checks
delivery into VRCFaceTracking.

The same gesture check can poll the public SDK for a paired Windows/Linux
comparison. With the original runtime running on Windows, set `PYTHONPATH`
to the project's `src` directory and run the following in x64 Python:

```powershell
py -3 -m sranipal_linux.eyelid_validation --sdk-library C:/path/to/SRanipal.dll --check-winks left
```

On Linux use `.venv/bin/python -m sranipal_linux.eyelid_validation --sdk-library build/native/libSRanipal.so --check-winks left`.
The SDK reports use host poll time and count each sequence/timestamp once.
Repeat with `right` to check the other side. SDK polling exposes reported
openness and its validity. Physical eyelid position requires a separate
ground truth measurement.

The wearable-only stream on the tested Vive Pro Eye supplies binary openness.
A passing blink test therefore does not establish half-open eyelids. For a
camera-based trial, after the ordinary tracking service has been stopped, use:

```sh
.venv/bin/python tools/headset_test.py --run eye --eye-keepalive --check-half-open --check-vrcft
```

Look left and right, then hold both eyes half open for a second, fully close
and reopen them, and repeat. Each eye must complete a blink. Both must supply valid
openness strictly between 0.3 and 0.7 together for at least 500 ms. Invalid samples,
nonincreasing timestamps and observation gaps over 100 ms break the held
interval. `expressions_by_eye` reports intermediate sample counts and the
longest observed interval; `half_open_check_passed` reports this extra check.
Changing images from both eyes and the ordinary gaze checks are also required.
The check rejects `--gaze-only`. These are observation criteria, not a claim
that a reported 0.5 equals a physically half-open eyelid. A short filtered
transition alone does not pass. The first physical trial passed stereo acquisition
and fractional module delivery but failed the 500 ms hold; a subsequent normal
session produced user-confirmed gradual avatar eyelids. The trial opens the eye USB interface;
do not start it alongside a running eye producer.

For a recurring eyelid-quality issue, add
`--record-eye-predictions eye-predictions.jsonl`. This opt-in recording saves
each raw model result, measured validity/openness, numerical thresholds,
presence/warmup counters, mapping branch and source-image identifiers.
It contains no camera images. The service creates it with owner-only access,
refuses an existing file and closes it after shutdown. Reconnecting service
runs use `.part2`, `.part3`, and so on. The JSON summary also includes bounded
`prediction_diagnostics` and `inference_cache` counters without recording.
These observations explain numerical branches; they do not establish physical
eyelid position or change any published value.

Add `--check-winks` to require independent eyelid control. Start with both
eyes open, hold one eye closed for a second while the other stays open,
reopen it, then repeat on the other side. Each side must complete a cycle
with at least 500 ms of continuously closed output. The opposite eye must
remain valid and at least 0.7 open throughout the cycle; the closed eye must
reach at most 0.3. Invalid samples, nonincreasing timestamps or gaps over
100 ms discard the candidate. Smooth closing and reopening are allowed,
but separate brief closures cannot add up to a hold. The report includes
`winks_by_eye` and `wink_check_passed`.

To check anatomical side identity, use `--check-winks left` and wink only
your left eye, or `--check-winks right` and wink only your right eye.
A completed held wink on the opposite reported side fails a directed trial.
The default both-side trial detects duplicated signals but cannot by itself
identify swapped sides. Side identity depends on following the instructions.
With `--check-vrcft`, `vrcft_wink_passed` additionally requires matching
closed/open pairs in the module output for each requested side, even if gaze
is unavailable during the wink. Module samples alone do not establish the
held cycle; that is checked in the SDK stream. A wink trial can use
`--gaze-only` to test binary eyelids, which does not demonstrate half-open
tracking. Combining it with `--check-half-open` requires camera images.

Both the first eye trial and the five-target comparison report `pupils_by_eye`.
Compare median diameter in SDK millimetres and median normalized sensor X/Y
at the same fixation under similar lighting on Linux and Windows. Diameter
and position each have their own validity bit. The report counts flagged and
finite samples separately, even when gaze is unavailable. Missing medians are
null. Nonpositive diameters and finite positions outside the unit square are
counted and retained in the statistics so a scale or mapping error is visible.
These measurements do not change the movement or blink pass criteria.

The runner pins the selected USB port when it launches the service. The service checks the physical port reported by the kernel on the opened USB file descriptor before claiming interface 0. If the node was reassigned to a tracker on another port, startup stops before any tracking command. This check requires Linux usbfs support for USBDEVFS_CONNINFO_EX.

The eye trial claims USB interface 0 on a single Tobii 2104:020f device.
It sends the installer's 24-byte metadata request and reads the reply, then
probes the tracker clock before opening a channel and subscribing to tracking
streams. A successful clock probe selects `ctrl1`. An unsupported control
selects `legacy`, whose clock samples use a request and reply. A disconnect,
short transfer or timeout during the probe ends startup. The report includes
`usb_device_info` and `clock_method` when service diagnostics are available.
Selecting `--eye-keepalive` also runs the HTC wake exchange throughout the trial.

The `usb_input_queue` field preserves the last observed active input queue.
`depth` and `transfer_bytes` give its configuration. `transfers_received`
and `bytes_received` count successful completions consumed during this
connection, including replies and image fragments. A zero-length completion
increments only the transfer count. `poll_timeouts` counts waits that returned
without a completion. Compare those counters with `streaming_wearable_events`,
`streaming_image_events` and the gaze sample counts to locate where data stops.

The eye trial and the supplied systemd unit send the Windows platform service’s
empty field lists for the wearable and stereo image subscriptions. Gaze samples
still need a source clock and frame number. Missing optional measurements clear
their associated SDK validity bits. The trial reports the IDs present in its
last decoded wearable event as `last_decoded_wearable_field_ids`, including a
decoded event that could not supply a timed SDK sample.
Timed recordings from this path preserve the partial-measurement setting for
offline replay. With raw service-message captures, select
`--allow-partial-measurements` explicitly to replay the same policy.

To preserve the eye inputs from this trial, add `--record-eye-events eye.bin`
to the eye command. The new owner-only file contains processed wearable and
eye-image events in service-message order, including subscribed startup images.
It excludes USB negotiation and control traffic. Recording is off by default.
Existing paths are refused. For an offline device-relative replay, run
`.venv/bin/sranipal-linux-readout eye.bin --format service --sdk-clock-offset-us 0`.
The report also gives the last observed streaming clock offset in microseconds.
A fixed-offset replay can differ from live timestamps when the offset changed
during the trial. To preserve those changes, add `--record-clock-offsets` alongside
`--record-eye-events eye.bin`. Replay the resulting file with
`.venv/bin/sranipal-linux-readout eye.bin --format timed-eye`. Each wearable
record carries the signed offset used at acquisition, so no external clock
argument is needed. Timed recordings also preserve the image association used by the service. For older timed files or fixed-offset SDK replay, use `--association` if the trial used a non-default policy. Replay does not reproduce host scheduling or time-based pending-frame expiry. Reconnecting service runs store each retry separately using
`.part2`, `.part3`, and so on.

**Face.** Attach the separate VIVE Facial Tracker. Open and close your mouth several times during capture.

```sh
.venv/bin/python tools/headset_test.py --run lip
```

The first test selects a V4L2 capture node on the 0bb4:0321 facial accessory, negotiates the stream and runs the locally installed lip model with native half ordering. The inventory reports a `camera_id` derived from the sysfs interface, USB ID, camera name, video index and available serial. The runner passes this selection into the service. If Linux renumbers the video node, the service can find the same camera again. It checks the opened descriptor before probing capture formats and again before configuring the stream. Two accessories with no serial on the same physical port can still be indistinguishable. Before configuring the opened V4L2 descriptor, the service compares its sysfs interface, USB identity, and any recorded serial and video index with its discovery snapshot. The product-name fallback and vendor packing query are omitted. Incorrect half ordering is one possible explanation for poor expression output.

The facial trial runs one inference per processed camera frame and publishes
both lip SDK versions. It counts a legacy sample when its sequence number and
timestamp match the observed v2 sample. The report gives this count in
`matched_legacy_sequences` and the largest change across all 27 legacy
weights in `legacy_weight_span`. For the jaw trial, `legacy_expression_span`
must exceed 0.01 across at least two matched samples. It uses slots 0–25
because slot 26 carries the presence score during sustained face absence.
The camera and v2 jaw checks must also pass.

**Reading the result.** The runner samples SDK frames from a private temporary directory and cleans it up afterward. Exit 0 means the service exited successfully, at least two frame sequence numbers were seen, and the sampled values varied by more than 0.01 in at least one component. Eye samples counted toward a passing capture must carry both direction-valid flags. The `gaze_by_eye` section also reports each eye's valid-sample count and largest direction-component change independently, so a monocular dropout is visible even when there are zero jointly valid samples. The guided gaze trial requires a component change above 0.01 in each eye. The eye test also samples the service's read-only diagnostics. It requires at least two distinct source images from each eye to have contributed to published frames. Changing gaze with a frozen camera or the initial zero-filled camera buffer can report `movement_observed: true` and `capture_passed: false`. The service counts the first image and each change in source frame number or timestamp independently for each eye. These counts include changes between diagnostic polls. The report also counts publications using the initial zero buffer, a changed pair, or the same pair identifiers as the previous publication. The trial also requires at least one change in the actual 100×100 image bytes from each eye. The first real image establishes a baseline. The initial zero buffer is excluded. The report exposes only the two change counts. Sensor noise alone can change pixels, so passing this check does not establish image quality or synchronized capture. The facial trial also requires the raw 320,000-byte camera input to change between at least two published frames. Its diagnostics report the number of such transitions as `pixel_changes`. This check catches a frozen capture even if the expression filter continues to settle. For the open-and-close mouth trial, `sdk_jaw_open_span` must exceed 0.01 on the SRanipal v2 JawOpen weight. Movement elsewhere in the first 37 weights can still set `movement_observed` without passing the trial. The VRCFaceTracking module combines JawOpen and MouthApeShape when computing its own jaw-open value. Exit 1 reports a setup or runner failure. Exit 2 means the active test did not establish changing output; inspect the service exit code and counts. These thresholds indicate activity. Gaze accuracy, expression correctness, full capture rate and parity with Windows require separate measurements. Ctrl+C ends a trial. The runner requests service shutdown on interruption and bounds its wait before terminating a stuck process.

At the end of either 15-second trial the producer checks for a publication
within the SDK reader’s 500 ms freshness window. The eye trial also checks
when each camera last supplied a distinct image to a published frame. Fresh
gaze arriving with one repeatedly reused image therefore fails the trial.
The producer checks before unsubscribing so normal shutdown latency does
not count against freshness. Earlier motion alone cannot pass a trial
whose output has stalled. A stale or interrupted trial returns a nonzero
service status and still runs the normal cleanup.

During synchronized streaming, `rejected_wearable_samples` counts framed
gaze events whose payload cannot be decoded using the selected field profile.
`last_wearable_decode_error` gives the most recent reason. A rejected sample
does not enter the measurement mailbox or advance the gaze and expression
filters. Later valid samples in the same USB read can still produce SDK
frames. Repeated missing-field errors can indicate that the tracker supplies
a different field set. Event recordings retain the rejected payload for
inspection. SDK replay skips it just as live processing does.

The corresponding `rejected_image_events` count and `last_image_decode_error`
cover malformed limited-image payloads and unsupported image regions. Rejection
preserves the pending eye image and the most recent complete stereo pair.
The next valid image follows the selected frame association and age policy.
For services using the optional foveated stream, the diagnostics also expose
`rejected_foveated_events` and `last_foveated_decode_error`. A rejected event
leaves the last successfully decoded foveated record available.

For a trial with zero gaze frames, the eye summary includes the last observed streaming clock status and rejection count. False with rejected samples means the service reached streaming and had not established a clock offset at that observation. Null means the runner saw no streaming diagnostics snapshot.

Both active tests report `publication_rate_hz` from the service's count of
completed SDK publications and their monotonic timestamps. It averages over
the first and last observed publications in diagnostics; repeated snapshots
of the same publication add no frames. The test reader can miss individual
frames without biasing this rate. `device_reported_rate_hz` is the most recent
gaze-frequency notification or the V4L2 driver's reported frame rate. Either
field can be null when insufficient evidence was available. Neither metric
measures an external application's callback rate or end-to-end latency.

The facial summary includes cumulative counts from the last diagnostics snapshot.
`frame_wait_timeouts` counts capture windows that ended without a usable buffer.
`missing_driver_frames` counts gaps between successive V4L2 buffer sequence
numbers, including across uint32 wrap. Damaged buffers returned by the driver
are counted separately in `damaged_frames`. The `short_frames` count covers
unflagged progressive buffers that lack any part of the last required image
row. Direct V4L2 capture checks the buffers already available and passes the
newest complete one to inference. An older complete buffer still supplies
the image if a newer one is damaged or short. `superseded_frames` counts
complete frames deliberately skipped when a newer complete one was ready.
`driver_frame_age_ms` measures the interval between the selected frame's
driver monotonic timestamp and the host copy, before prediction. A missing,
nonmonotonic or future timestamp yields null. The value may include exposure
time if the driver timestamps the start of exposure.
Duplicate or backward sequence
numbers increment `driver_sequence_discontinuities` and restart the gap
comparison. `mean_tracker_processing_ms` measures preprocessing, inference
and expression postprocessing per completed tracker call. It excludes camera
wait and SDK publication. Compare this time with the reported frame interval
when investigating throughput. A sequence gap alone cannot identify its cause.

The eye summary includes `sampled_tracking_improvements`. Each entry gives
the SDK code and name and the number of observed frames carrying that code.
A repeated code within a frame counts once. These counts describe sampled
feedback and do not change the movement test's pass criteria.

### Measuring gaze after the first capture

#### Monado with xrizer

The locally inspected xrizer source rejects OpenVR overlay applications and
does not implement `SetOverlayRaw`. Use the native OpenXR backend for this
configuration. It requires `XR_EXTX_overlay` and `XR_MNDX_egl_enable`; the helper
creates a separate overlay session and never falls back to a foreground scene
application. The installed Monado build contains both extensions, but physical
presentation has not yet been verified.

Build the helper with the project's normal CMake build. OpenXR, EGL and OpenGL
development files must be available; otherwise CMake reports that the optional
helper was omitted. With `./start-tracking --eye-images` already publishing,
this first trial displays five targets and reads the existing SDK frames. It
does not send calibration commands or open a second eye stream:

```sh
.venv/bin/python -m sranipal_linux.gaze_validation \
  --backend openxr --seconds 2 --settle-seconds 2 > linux-before.json
```

Check that the targets are visible, upright and fixed relative to the headset,
and that the running VR application remains present. The report includes
`presentation_backend: "openxr"`. The same coordinate conventions below apply
to OpenXR. Passing the sampling gate alone does not establish correct target
placement or gaze accuracy.

After presentation is verified and the wearer is ready for calibration:

```sh
.venv/bin/python -m sranipal_linux.calibration_vr_client \
  --backend openxr --frame headset --target-profile windows-five \
  --new-handle --automatic --fit-guide --save-local
```

This command shows fitting guidance, sets lens spacing, clears the active
calibration dataset, collects five points, computes, stops and saves the
resulting profile. Unlike the preceding measurement command, it changes the
tracker's calibration. The OpenXR backend has no portable dashboard visibility
query; SteamVR dashboard cancellation is available only with the OpenVR backend.
The native helper reports rendering loss as a presentation error. Runtime and
presentation acceptance, real cancellation, profile persistence and accuracy
still require physical validation.

The SDK presenter and the fixation trial select native OpenXR when the active
Linux OpenXR manifest identifies Monado. They check `XR_RUNTIME_JSON` first,
then the active runtime in the user and system OpenXR configuration directories.
To select the presenter explicitly, set `SRANIPAL_LINUX_CALIBRATION_BACKEND=openxr`
or pass `--backend openxr` to the presentation CLI. The helper is discovered on
`PATH`, beside the current Python executable, or in the checkout's
`build/native` directory. Set `SRANIPAL_LINUX_OPENXR_HELPER` or pass
`--openxr-helper /absolute/path/to/helper` to select its executable.

With Envision, start the XR service before launching the Steam application that
calls the SDK. Envision installs the selected profile's
`$XDG_CONFIG_HOME/openxr/1/active_runtime.json` (by default
`~/.config/openxr/1/active_runtime.json`) before starting Monado and restores
the previous selection when the service exits. It requests OpenXR runtime
import for new Steam Linux Runtime sniper and soldier containers through
`PRESSURE_VESSEL_IMPORT_OPENXR_1_RUNTIMES=1`. An existing container may need
to be relaunched to pick up that selection. [Envision service startup and shutdown](https://gitlab.com/gabmus/envision/-/blob/d2b5045774f021013ce4ab9e0df5e6a53c70d646/src/ui/app.rs)

For a host-side SDK client launched separately from Envision, if its OpenXR
configuration directory differs, set `XR_RUNTIME_JSON` for that client to the
running profile's readable manifest. For the built-in Lighthouse profile on
this machine the path is
`$HOME/.local/share/envision/prefixes/lighthouse_default/share/openxr/1/openxr_monado.json`.
The runtime library referenced by the manifest and the Monado service socket
must also be visible to the client.

#### SteamVR / OpenVR

With SteamVR running and the headset on, follow the dot through five positions. This command starts a private wearable gaze stream, gives you two seconds to find each dot, measures for two seconds, and closes the stream. It leaves the calibration profile alone. Run it with the eye device available to this process.

```sh
.venv/bin/python tools/headset_test.py --run fixation --eye-keepalive > linux.json
```

If the Linux eye service is already publishing SDK frames, use the reader below with that service. An operator can omit `--settle-seconds` and press Enter when the wearer is steady at each dot. On SteamVR both commands load `libopenvr_api.so` by default. Set `SRANIPAL_LINUX_OPENVR_LIBRARY` to its full path for a nonstandard location.

```sh
.venv/bin/python -m sranipal_linux.gaze_validation \
  --seconds 2 --settle-seconds 2 > linux.json
```

The Windows dashboard copies the SDK eye position X and reverses gaze direction X. Expressed in headset-local OpenVR coordinates, the eye position is `(x, y, -z)` in millimetres times 0.001, and the direction is the normalized `(-x, y, -z)`. The Linux and Windows measurement commands now use this convention by default. The report records the ray model and both conversions. The optional `--sdk-from-openvr` retains the older single-matrix convention for comparison with a run that explicitly used the same map.

The report records target positions, distinct observed SDK publications and separate left, right and combined angular errors. Each angle uses the vector from the sample's eye origin to the dot. A missing origin, missing direction or zero-length ray contributes no angle. Device acquisition and display latency can affect the result.

For each fixation the report includes signed median horizontal and vertical
errors in headset-local OpenVR coordinates. Positive means gaze landed to the
right or above the target. Opposite horizontal errors at the left and right
targets can reveal an axis reversal in tracking or in the supplied coordinate
map. Horizontal errors wrap at 180 degrees. A vertical ray has no defined
horizontal angle; an ambiguous circular center also yields a null median.
The initial 15-second movement trial has no known fixation targets and cannot
establish direction or accuracy.

The five-target report includes `target_excursions` for the left, right and
combined gaze rays. It measures the horizontal change across each row and the
vertical change along each column. Each pair reports the target angle, the
observed gaze angle and their ratio (`gain`). Both angles are changes between
the two fixation medians, in degrees. The expected angle accounts for the eye
origin reported at each fixation. A gain of 1 follows the full target movement,
0 indicates no measured movement on that axis, and a negative value means
the measured movement was reversed. A missing angle gives a null gain. Read
gain alongside absolute target error, sample counts and precision.

The OpenVR trial queries the compositor about the specific target overlay
before and after each sampling window. A hidden target aborts the trial.
OpenVR calibration also checks this overlay immediately before collecting a
target. The query establishes the compositor's visibility state at the time
of each check. Whether the wearer saw and fixated the target still requires
their participation.

Each eye and the combined ray also report tracking continuity for that
fixation. A loss starts on the first observed unusable ray after a usable one.
The longest completed recovery spans the first unusable sample to the next
usable one. A loss still pending on the last sample is reported separately.
Initial acquisition and intervals without new samples do not start losses.
The separate `max_interval_without_observation_ms` includes the gaps at both
ends of the fixation window. It equals the full window when no frame was observed.
Each target also records how many polls returned no frame and how many separate
episodes those polls formed. The public SDK reader skips a frame already held
when sampling begins. If the getter initially returns `DATA_NOT_FOUND`, the
first previously unseen frame counts toward that target. The reader uses the
SDK sequence and timestamp to recognize cached records across all five targets.
The sample-to-sample precision calculation excludes angular
movement across a no-frame episode, even if the SDK resumes at the next sequence
number.
These timings use the report's sample time source and can miss changes between
polls. Counts describe gaze-ray availability; the SDK's raw `no_user` byte
alone does not establish whether the headset was worn.

Repeat after calibration with the same timing and setup, saving the output as `after.json`. Compare the per-target median errors together with the usable sample counts. The `binocular_samples` count includes publications with finite usable rays from both eyes in the same frame. Exit 0 requires at least one such publication at every target. Exit 2 means some targets lack usable binocular coverage. Read the reported angles to judge accuracy.

For a Windows reference trial, use x64 Python with the project source on its
import path, the installed Windows tracking runtime running, and the x64 SDK
and OpenVR libraries. Run the same five fixations with the same headset fit,
calibration condition, ray model and timing. From the project directory in PowerShell, run

```powershell
$env:PYTHONPATH = "$PWD/src"
py -3 -m sranipal_linux.gaze_validation --library C:/path/to/openvr_api.dll --sdk-library C:/path/to/SRanipal.dll --seconds 2 --settle-seconds 2 > windows.json
```

The optional SDK reader initializes Eye v2, polls `GetEyeData_v2`, and releases
Eye v2 on exit. The report records the SDK library SHA-256 and identifies the time source. The SDK exposes the
latest frame to the poller, so the first sequence/timestamp pair at each target
is discarded until a different pair arrives. Compare per-target angular errors
and binocular coverage across systems. SDK poll time and Linux publication
time do not establish acquisition latency.

The fixation command runs the selected native SDK in a child process. The
SDK worker records the timestamp immediately after the getter returns. By
default an initialization, read or release that takes over 10 seconds ends
the trial. Use `--sdk-call-timeout SECONDS` if startup needs longer. An
interrupted command exits with status 1 and emits JSON with
`trial_complete: false`, an error and the targets whose observation windows
finished. The comparison tool rejects interrupted runs, including a failure
to release the SDK after the fifth target.

The private headset runner (`tools/headset_test.py --run fixation`) also writes
the completed targets to JSON if its eye service exits, the presenter fails, or
you press Ctrl+C. A failed stream shutdown leaves the trial incomplete even if
all five targets were observed. Ctrl+C returns exit code 130.


Eye trial reports include the counts of wearable gaze events and limited-image
events received during streaming at the last diagnostic observation. An image
event can carry one eye. The counts exclude events received during setup.
`unsynchronized_measurements` counts gaze events skipped before an offset
was available. `clock_age_dropped_measurements` counts those skipped under
the optional clock-age limit. Stereo assembly can retain an image from before
the first usable clock sample and pair it with the other eye afterward.

To use SDK poll-return timing on both systems, pass
`--sdk-library build/native/libSRanipal.so` during the Linux fixation run
with the eye service running. The resulting report also identifies that
SDK build by its hash.

Compare the saved Windows reference and Linux candidate reports from the
project directory:

```sh
.venv/bin/python -m sranipal_linux.gaze_comparison windows.json linux.json
```

The comparison checks that both reports used the same ray model, transforms,
observation times, target positions and order. It lists the settling times for
each run. A null value identifies manual advancement in these reports.
For each target it gives candidate-minus-reference
differences in median angular error, signed horizontal and vertical error,
and the fraction of observed frames with usable gaze. Horizontal differences
wrap at 180 degrees. Exit 2 indicates missing binocular coverage at one or
more targets. Missing measurements produce null differences.
For the original five-target layout the comparison also gives each run's
measured excursions and gain, and the difference between runs. Older reports
without separate gaze and target angles retain their other comparisons.

The table for each target also compares per-eye pupil diameter in millimeters,
normalized sensor X and Y, and the fraction of samples with each pupil validity
bit. Each gaze ray has its own loss count, reacquisition count, longest observed
recovery and end-of-window loss state. The target's no-frame episode count and
longest gap between observations help distinguish missing publications from an
invalid ray in a delivered frame. Fields absent in an older report give null
differences.

Each new fixation report also measures precision as the root mean square
angular change between consecutive usable gaze directions in degrees.
The report includes the number of pairs contributing to this measurement.
An invalid ray, repeated sequence or skipped sequence breaks the pair.
Low angular change can also occur with a frozen gaze direction, so interpret
precision together with target accuracy, coverage and the movement trial.
Older reports can be compared on their available measurements.

### Comparing eye expressions on identical camera images

On the x64 Windows reference host, start SRanipal, enable eye tracking and
wear the Vive Pro Eye. Use x64 Python 3.10 or newer. Put the matching
`SRanipal.dll` and `ViveSR_Client.dll` from one SDK distribution in the same
directory. Recording uses the Python standard library. Choose a private
destination directory accessible only to your account. The capture contains
images of both eyes.

To record all 30 v2 predictor slots, run the following from the project
directory. Look left and right, blink, then briefly hold each eye partially
closed. Choose a fresh filename for each take.

```powershell
$env:PYTHONPATH = "$PWD/src"
py -3 -m sranipal_linux.eye_validation --version 2 --sdk-library C:/path/to/SRanipal.dll --record-only eye-v2-reference.bin --frames 300 --seconds 10
```

Transfer the archive privately to the Linux host and run the replay.

```sh
.venv/bin/python -m sranipal_linux.eye_validation --replay eye-v2-reference.bin
```

The recorder uses `Initial(2)` and `Release(2)`. It reads the v2 predictor's
30 floats, packed 200 × 100 preview, sequence and timestamp from module 14.
It reads the origin-valid bits for the corresponding eyes from camera module
11. Each module read checks the sequence and timestamp before and after
copying the other fields. Up to 32 recent observations per module can be
paired across polls. A pair is accepted only when both metadata values and
all 20,000 preview bytes agree. The capture report counts changes during a
read, metadata matches with different images and empty startup pairs.
Pairing assumes a module does not reuse both identifiers within one read.
Both SDK builds were exercised under Wine with held synthetic frames,
including all four fields, repeated metadata descriptors, and the original
client's size query. A physical Windows capture is still needed.

The v2 archive contains each accepted pair in predictor observation order and
the SDK SHA-256. The capture report also gives the transport DLL SHA-256.
Replay reports mean and maximum absolute differences and reference variation
for each of the 30 slots. It also counts missing sequence transitions,
all-zero previews, preview changes and valid origins for each eye. Small
differences on unchanging frames give little evidence about expression
tracking. Replay starts with fresh prediction history. Earlier Windows
frames, frames missed by polling and prediction bypass can affect the
comparison. Gaze-direction accuracy is measured separately in the fixation
trial.

Omit `--version 2` to capture the legacy `GetEyeDataAndImage` interface,
which supplies six predictor slots, the camera measurement and a packed
preview. Existing legacy archives replay with the same command. Slots 2 and
3 supply left and right openness in the legacy polling getter.

The recorder accepts 1–300 frames and up to 60 seconds of polling. The v2
worker has ten additional seconds for startup and SDK teardown before a
blocked native call is terminated. Exit 0 indicates that the requested
number of records was collected, exit 2 preserves a partial archive and exit
1 reports a recording or replay error. Existing destination files are
preserved.

### Comparing facial predictions with the Windows SDK

On the x64 Windows reference host, start the original facial tracking runtime
with the facial accessory attached. Use x64 Python with NumPy, OpenCV and the
project source and local model available. From the project directory run:

```powershell
$env:PYTHONPATH = "$PWD/src"
py -3 -m sranipal_linux.lip_validation --sdk-library C:/path/to/SRanipal.dll --frames 120 --seconds 10 > face-reference.json
```

Move your mouth during capture. Each successful public Lip v2 getter supplies
the SDK weights and its 800×400 preview in one call. After releasing the SDK,
the command feeds the captured previews in order into the Linux project's
predictor. By default images stay in process memory. The JSON contains the SDK hash,
number of changed previews and per-slot mean and maximum absolute differences
for all 60 slots. The 37 named expressions have their SDK names. Exit 0 means
the requested sample count was collected; exit 2 indicates a partial capture.
The `reference_span` and `replay_span` fields give each slot’s maximum minus
minimum value. A zero difference on a slot that stayed constant throughout
the run provides no evidence about how it responds to movement.

For a Windows reference machine with just the running SRanipal runtime,
the project source and x64 Python 3.10 or newer, record directly:

```powershell
$env:PYTHONPATH = "$PWD/src"
py -3 -m sranipal_linux.lip_validation --sdk-library C:/path/to/SRanipal.dll --record-only face-reference.bin --frames 120
```

The recorder uses the Python standard library. To save the same archive
while also comparing predictions on Windows, use `--save-capture` in place
of `--record-only`. The file contains
the facial camera images, SDK weights, frame numbers, timestamps, SDK library
hash and requested sample count. The command requires a new filename. Copy
the file to the Linux project and run:

```sh
.venv/bin/python -m sranipal_linux.lip_validation --replay face-reference.bin
```

Replay checks the file checksum, selects the recorded SDK version and uses
the bundled predictor. It needs no headset or Windows library. The report
counts skipped sequence numbers, repeated numbers, and backward jumps.
Repeated polls with identical metadata, preview and weights are collapsed.
A changed preview or weight vector with reused metadata is retained.
Both sequence and timestamp deltas use unsigned 32-bit arithmetic so a
normal wrap counts as a forward step. A jump of half the counter range or
more is reported as backward or reset. These counters alone cannot establish
whether the producer restarted. A partial capture retains its requested count
and returns exit 2 on replay.

The facial recorder runs the native SDK in a child process. The parent
enforces `--seconds` plus a ten-second allowance for startup and teardown.
The recorder calls `Initial` directly. Both reference Windows SDKs supported
this startup sequence in the offline getter trial.
If a native call hangs or fails, the command exits 1 and reports the error.
When an archive was requested, it saves every complete getter result obtained
before the failure. A failure before the first result creates no archive.
Replay checks the saved samples against the requested count. For example, a
failure during SDK release can leave a complete, replayable sample set.

The SDK timestamp deltas describe spacing between the recorded frames.
Measuring latency from camera exposure to application delivery requires a
separate clock measurement. A gap in SDK frame numbers can also hide inputs
that updated the Windows model's expression history.

For the legacy Lip v1 comparison, add `--version 1` to the same command.
It initializes the legacy module, reads `GetLipData` and replays the preview
through the v1 postprocessor. Its 27 weights are reported by numeric index.
For a local v1 check the Linux facial service must publish v1 frames with
previews (`--version 1 --preview` or `--version both --preview`).

The comparison assumes the SDK preview contains the packed pixels used for that
prediction. The physical camera trial must check that assumption. The replay
starts with fresh filter history. The Windows runtime may have processed earlier
frames or frames skipped by polling. Inspect sequence discontinuities and preview
changes when interpreting differences. A run through the Linux library with a
preview-enabled lip service exercises the comparison locally.

### Facial tracker opens at 60 Hz but delivers zero frames

A host trial with the 0bb4:0321 accessory reached V4L2 streaming at a
driver-reported 60 Hz and counted 14 frame waits with no SDK output. The
tracker has a separate UVC extension command controlling video delivery.
To test that switch, close other facial camera clients and run:

```sh
.venv/bin/python tools/headset_test.py --run lip --enable-facial-stream
```

The service verifies the opened USB identity, extension GUID, selector and
report size, enables the accessory stream for the trial, and sends a disable
on normal shutdown or handled failure. This trial changes neither sensor
registers nor firmware. A nonzero frame count establishes delivery. Both SDK
versions and the jaw-motion check must also pass for a successful trial.
The switch is documented in the [VIVE Facial Tracker protocol investigation](https://docs.babble.diy/blog/reverse-engineering-the-vive-facial-tracker)
and the [Linux activation implementation](https://gist.github.com/Naraenda/db5a0e20135b60f96e9f85173386b28b).

If pixels change but v2 weights stay flat, repeat with `--compare-lip-packing`.
The trial keeps up to 30 packed previews in memory at half-second intervals
and evaluates both camera half orders after the service closes. Its report
compares raw presence scores against the original 0.4 threshold. Live
diagnostics also count frames that reached the expression stage after warm-up.
The `effective_packing` field gives the order used for live inference. When
that order is available, `native` and `swapped` in the comparison always
refer to the original camera bytes, even if the SDK preview was already swapped.
The comparison uses the same images for both orders and writes no image archive.

### Eye startup from HTC status reports

On the connected Vive Pro Eye, one explicit request produced 38 valid status
reports while the Tobii USB device was absent. In a subsequent six-second
trial the runner sent 12 keepalive responses. Of 115 valid reports, one had
status 0 and 114 had status 1. Linux detected Tobii after the exchange.
To reproduce only this step, use `--run hid --eye-keepalive`. To maintain
the exchange during acquisition, use:

```sh
.venv/bin/python tools/headset_test.py --run eye --eye-keepalive --check-blinks
```

Both the standalone HID trial and the eye capture recheck the selected
physical USB port and status usage on the open HID descriptor. The eye trial
allows eight seconds for enumeration and interface acquisition. If the first
Tobii node disappears during open or claim, the trial waits for that same port
within the original deadline. It maintains the keepalive through capture and
shutdown.

The eye trial now includes `startup.last_operation`. If a USB negotiation
reply fails, this field identifies the pending phase, opcode and request ID.
If the exchange stops before negotiation, it identifies the discovery, claim,
device information, clock or channel operation reached by the launcher.
`startup.hid` records valid and ignored input counts, the status-code histogram,
and successful request and keepalive write counts when a worker was available.
The counters measure the control exchange. Binocular gaze and blink criteria
are evaluated from the SDK stream. A timed-out service still returns the last
available startup observations and sets `trial_deadline_exceeded`.

### Wearable gaze when the image subscription is denied

Two Vive Pro Eye runs negotiated version 65544, acknowledged the wearable
stream (`0x505`), then returned `0x20000505` for the limited-image
subscription (`0x508`). The bundled Tobii service names that reply
`TTP_PARSER_ERROR_PROTOCOL_UNAUTHORIZED`. Neither run produced an SDK frame.
Windows error decoder comparison

To test the acknowledged wearable stream on its own, wear the headset, look
left and right, and slowly close and reopen both eyes several times.

```sh
.venv/bin/python tools/headset_test.py --run eye --eye-keepalive --gaze-only --check-blinks
```

`binocular_gaze_passed` requires fresh SDK output and changing valid
directions on both sides. `blink_check_passed` uses the tracker's measured
openness when each eye marks it valid. The JSON reports pupil measurements
and validity separately. `stereo_images_passed` and the per-eye expression
spans are null in this mode. The image-based wide, squeeze, and
frown predictions require the limited-image stream. For a full trial,
omit `--gaze-only` to require changing images from both cameras.

The first physical wearable-only run passed at 120.0 Hz. It produced 387
simultaneously valid binocular gaze samples in 1,797 sampled frames and
reported headset-position feedback on 1,588. Both eyes supplied valid openness
throughout. The trial detected nine left and four right open–close–open cycles.
Subsequent runs report `binocular_gaze_coverage.both_open` to measure gaze
availability while both eyes report openness of at least 0.7. This breakdown
requires new samples. Angular accuracy requires fixation on measured targets.
Physical trial summary

To check the data at the VRCFaceTracking module boundary, wear the headset,
keep your eyes open and look left and right during this trial:

```sh
.venv/bin/python tools/headset_test.py --run eye --eye-keepalive --gaze-only --check-vrcft
```

With `--gaze-only`, the helper starts a private wearable-only runtime; omitting
that flag requests the full camera pipeline. It starts the rebuilt SRanipal module
and the existing VRCFaceTracking 6.0 ModuleProcess on loopback. It compares
both eye directions, pupil diameters and measured openness in the unified
output with the SDK frame sampled in the preceding 500 ms, including the
module's X-axis conversion and unavailable-value convention. A pass requires
changing, valid binocular gaze among the matches and a teardown acknowledgment.
The device can publish faster than the observer samples. Repeated matching
updates count separately in `vrcft_module.matching_binocular_updates`.
`binocular_gaze_coverage.both_open` gives the fraction of sampled open-eye
frames with valid gaze on both sides. A low fraction can coexist with a
passing transport test.

With `--check-half-open --check-vrcft`, the module must also deliver a
simultaneous 500 ms half-open hold. The comparison uses successive module
updates that match distinguishable SDK samples. During the hold, move your
gaze slightly so successive SDK measurements can be distinguished.
`vrcft_module.matched_bilateral_half_open` reports the measured hold, and
`vrcft_half_open_passed` gives the module result.

Defaults use the project build at `build/vrcft-linux` and the Steam
installation under `~/.local/share/Steam/steamapps/common/VRCFaceTracking`.
Use `--vrcft-dir` and `--vrcft-module` to select other paths. This trial
uses a temporary frame directory and leaves desktop module selection alone.

The first physical module trial passed. The tracker published 1,797 frames
at 120.03 Hz. The module produced 2,871 unified updates, with 1,420 matching
recent SDK measurements and valid gaze on both sides. Both gaze directions
were valid in 912 of the 1,136 frames where the tracker reported both eyes
open (80.3%). It reported at least one closed eye in the other 661 frames.
This trial leaves the cause of the unavailable gaze and angular accuracy
unresolved. Physical module trial

### Facial sensor configuration

The stream-only test produced camera frames while neither image-half order
provided sustained face detection. To exercise the Windows camera sensor
settings before stream enable, run:

```sh
.venv/bin/python tools/headset_test.py --run lip --configure-facial-sensor --compare-lip-packing
```

This sends 11 register writes to the verified facial accessory. The reports
match the initializer at RVA 0x5470 and packing routine at RVA 0x4df0 in
LCameraModule.dll for both supported property lengths. Each response must
acknowledge the command before the next register is sent. By default the
configured trial then queries the camera's half order, applies it to both lip
models and SDK previews, and starts capture. A failed query ends the trial
before video starts. To reproduce a fixed order during a configured trial,
pass `--lip-packing native` or `--lip-packing swap-halves`. The stream-only
trial still defaults to native order. Configured shutdown sends Stop, closes V4L2 streaming, writes zero to sensor
register 0 as the Windows Release helper does, and sends its final stream-off.
An interrupted initialization also attempts release on the same descriptor.
Release does not restore all previous sensor settings. Add `--check-vrcft` to
compare all 51 facial expressions assigned by the Linux module with the SDK in a
separate VRCFaceTracking module process. A matching update requires all 51 values
to agree with one recently observed SDK sample. The trial uses jaw movement for
the movement check. Expressions driven by the same SDK weight can move together.
The real tracker selected native packing and returned 0x55 for the start
exchange. All 738 observed v1/v2 sequences matched, and the v2 JawOpen span
was 0.984. The kernel delivered changing pixels with zero frame wait
timeouts. The service published at 49.8 Hz against the device's reported
60 Hz. It replaced 157 queued frames with newer ones before processing.
Physical facial trial

### Sustained facial publication

The facial service sets a default of four OpenBLAS threads, reduced to the number of logical CPUs available to the process. Explicit OpenBLAS, GOTO or OpenMP thread settings take precedence. SDK applications importing the model directly keep their process-wide settings. OpenBLAS reads its configuration when it initializes. [OpenBLAS runtime variables](https://www.openmathlib.org/OpenBLAS/docs/runtime_variables/)

To repeat the hardware trial for one minute, wear the headset, relax your face for the first few seconds and then open and close your mouth several times.

```sh
.venv/bin/python tools/headset_test.py --run lip --duration 60 --configure-facial-sensor --check-vrcft
```

Compare `publication_rate_hz` with `device_reported_rate_hz`. `mean_capture_to_output_ms` starts when Linux finishes copying the camera frame and ends after the last selected SDK version publishes. `capture_to_output_samples` counts timed frames. `captures_over_frame_interval` counts those taking longer than one camera interval and is null when the camera rate is unknown. `driver_frame_age_ms` covers a different interval, from the driver's monotonic timestamp to the host copy. `superseded_frames` counts queued frames replaced by a newer one. VRCFaceTracking can read the same SDK frame more than once.

### Both trackers in one VRCFaceTracking update

Wear the headset with the facial tracker aimed at your mouth. Look left and
right while opening and closing your mouth. Run the joint trial from the
project directory.

```sh
.venv/bin/python tools/headset_test.py --run both --eye-keepalive --configure-facial-sensor
```

The joint report includes the same facial timing measurements in `facial_timing`. Its `publication_rate_hz` comes from the facial producer. The default trial lasts 15 seconds. Add `--duration 60` to measure one minute with both trackers active.

The eye host serves both SDK families. The facial producer supplies v1/v2
data in their shared private frame directory. One instance of the installed
VRCFaceTracking module process initializes both channels. Each counted
joint update must match recent frames from both producers in the **same
packet**. The test requires both eyes' valid gaze directions and the jaw
opening to change, joint matches spanning at least one second, clean producer
exits and a module teardown acknowledgment. IPC updates can repeat sensor
frames. The test measures joint delivery and movement, leaving exposure-time
synchronization and angular accuracy to separate checks.

In a 60-second physical run, the module returned 1,281 updates that matched
both recent SDK streams, with 32.11 seconds between the first and last
match. The facial producer published at 60.28 Hz with zero missing or
superseded driver frames. The host observed 7,196 distinct eye sequences
and 3,610 facial sequences. Both services exited successfully.
Recorded joint trial

New runs report `gaze_availability_updates` for the two directions in the
IPC packet and `recent_sdk_value_matches` for channel values found by the
SDK observer. The two sets of counts each sum to `unified_updates`.
`usable_binocular_and_jaw_updates` counts packets with finite, available
gaze for each eye and jaw opening, including packets the SDK observer missed.
A packet carrying unavailable gaze can still match an observed SDK tuple.
`joint_observation_timing` measures from the first to the last received
update and locates gaps before, between and after qualifying joint matches.
IPC packets can repeat the same sample. These counts describe received
updates, and the observer can miss SDK publications between polls.
