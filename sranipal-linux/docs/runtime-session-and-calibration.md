# Runtime session and calibration implementation

The Linux modules run without HTC/Tobii host executable binaries. The connected
headset has demonstrated gaze, pupils, stereo eye images and eye/facial delivery
to VRCFaceTracking. Hardware calibration and physical reconnect remain unverified.
[FEATURE-PARITY.md](FEATURE-PARITY.md) tracks current acceptance evidence.

This document also retains incremental synthetic comparisons and source-analysis
notes. Their stated test boundaries distinguish original-instruction comparisons,
mocked I/O and later physical observations; a recovered request alone does not
establish device acceptance.

## Standalone Rust device calibration

`sranipal-host --live` starts the wearable eye producer with `--calibration-api`.
An independently started `sranipal-eye --live` accepts the same option. Once
streaming, the producer serves `eye-calibration.sock` in the frame directory.
The Rust host forwards SDK camera properties there. A Linux SDK client only
needs the host's discovery record. The native producer links to system
`libsqlite3` and reserves handles in `calibration-handles.sqlite3` so a
restarted producer can reject an earlier handle.

The native eye service issues IPD, Start, Clear, Collect, Compute and Stop on
its established USB connection. A reply must match the channel, request ID and
opcode before the caller receives a device result. Gaze can advance while
a request is pending. The service retrieves changed profile data with opcode
1100 and checks the headset serial and observed profile generation before
saving it. After a successful Stop, a changed ID in the same USB read is
processed before the service decides whether to apply an archive with 1110.
For an interactive Stop, the tracker can report that calibration is already
inactive (opcode 1020, status `0x20000508`, empty payload). The SDK reports
error 1026 for that command. The caller can release its handle and start
another calibration. This path skips profile upload and retains the saved
archive. The Python and Rust services both use this interpretation of the
Windows Stop response.

An explicitly requested startup restore uses `--restore-calibration`.
`--calibration-no-local-profile` disables automatic profile saves and Stop-time
restore on the independently started producer.

A lost calibration write can leave the headset in calibration mode. The
producer marks the session unresolved and prevents automatic reconnect after
an uncertain mutation. An acknowledged Start still requires a settled Stop.
A Start queued behind a read can be retired without sending it. In the USB
loss simulation, the SDK continued to receive gaze after Start timed out and
the late reply did not change the reported result. An explicitly restarted
producer rejected the old handle and published fresh gaze without replaying
the command. Calibration and device-loss trials

The bundled `LaunchEyeCalibration` display is the Python
`sranipal-linux-calibrate-vr` presenter. A Linux SDK launch exercised fitting
and five targets on a simulated display. Headset-visible targets, angular
accuracy before and after calibration, and profile retention after power
cycling still need physical validation. In the tested Wine profiles the
original Windows `EyeCalibration_Initial` returned 1025 before any host
request. The original ViveSR camera-property clients could reach the native
device owner. SDK and presenter results

## Calibration

`tobii_commands.py` implements start (1010), stop (1020), collect 2D/3D
(1030/1031), collect 2D with an eye result (1032), discard 2D/3D (1080/1081), compute (1070), compute with per-eye
result (1071), clear (1060), retrieve (1100), and apply (1110).
Coordinates follow the source float32-to-signed-Q42 conversion, retaining
caller/source units. Point collection has an explicit eye selector (1/2/3).

The service's two-vector lens-configuration command (1470) is also exposed
through `CalibrationMaintenance.set_lens_configuration(first, second)` while
calibration is idle. Each argument contains three explicitly supplied source
coordinates. Their device-specific interpretation, units, limits and effect
on headset calibration remain unverified; no values are chosen automatically.
The HTC camera's IPD configuration path converts a source float32 input into
vectors `(ipd / 2 * 1000, 0, 0)` and `(-ipd / 2 * 1000, 0, 0)`, rounding
after each float operation. `CalibrationMaintenance.set_ipd(value)` applies
that conversion before issuing the same lens request. The conversion matches
the original camera instructions in 1,006 synthetic cases, including signed
zero; see `evidence/ipd-lens-conversion.json`. The bundled calibration app
passes OpenVR's `Prop_UserIpdMeters_Float` (property 2003) to this path, so
the input is in meters. It uses 0.063 m if OpenVR or the property is
unavailable. `select_ipd_meters` reproduces this policy when an embedding
application supplies the query result. `query_openvr_ipd` can explicitly load a
caller-selected OpenVR library, initialize as a background app, query the HMD's
IPD and shut down its connection. The opt-in console command `ipd-openvr
LIBRARY` applies the selected value through the lens request; this can start or
connect to SteamVR and can change device calibration. It is never automatic.
The original managed method identity, property value and error-success value
are checked by `legacy-managed-abi`. The query ABI is tested against a fake
runtime and the installed OpenVR C header. No live OpenVR query was performed.
The valid range, device acceptance and lens-axis convention remain unverified.

The empty request form has no payload prefix. Nonempty bodies have a zero
two-byte prefix. All request bytes match the original platform service
1.16.36.0 across 1,400 requests, including 100 lens configurations and
100 opcode-1032 collections. Another 300 response payloads match the original
primitive readers. Opcodes 1032 and 1071 return one tag-2 uint32 mapped to
internal schema ID 1. Opcode 1100 returns a tag-0x15 blob.
Calibration command and response comparisons

With a negotiated version, the Linux service checks tracker-state, lens and 3D
calibration requests against protocol 0x10004. Enabled-eye queries and updates
require 0x10007. Per-eye compute and 2D monocular collection/discard require
0x10008. Selecting eye 1 or 2 on a 2D collection uses opcode 1032 and returns
the raw and projected result. A caller can request that result for both eyes
with `workflow.collect(point, per_eye_results=True)`. Ordinary binocular 2D
calibration and compute remain available on earlier negotiated protocols.
The original USB control branches were executed at all nine advertised versions.
Physical support still depends on the connected device.
Version comparisons

`CalibrationSession` is our host lifecycle implementation. Only matching,
timely, well-formed acknowledgments advance it. Device rejection restores the
prior state; transport failure or timeout makes the outcome uncertain. No
automatic resend or assumed device rollback occurs. Reconciliation requires
actual device state. A compute acknowledgment is not calibration-quality proof.

`CalibrationWorkflow` adds a user-directed sequence over the existing session:
start, clear, collect or discard explicitly supplied targets, compute and stop. It records a
point only after a successful acknowledgment, permits explicit retry after
device rejection, and moves to an uncertain state on timeout or disconnect.
In the standalone calibration console, `query-state` reads the tracker’s
calibration-active field. The console reports active, inactive or unknown
when the matching reply arrives. This observation leaves the workflow state
unchanged. After independently confirming the state, enter `reconcile active`
or `reconcile inactive` to recover an uncertain workflow or maintenance
operation. Reconciliation itself sends no device command. An active recovery
resumes collection with unknown point inventory and compute status. An
inactive recovery allows a new calibration or maintenance request. The console rejects
reconciliation while a device request is pending.
An explicitly rejected start releases the workflow for idle maintenance or a
new operator-issued start attempt. A second calibration request arriving while
a reply is pending leaves the first transaction and its acknowledgment intact.
An accepted clear discards recorded points and the previous compute result;
a rejected clear preserves them. The service's clear handler has an explicit
device error for calibration not started, so the Linux session requires an
active calibration before sending it. See `evidence/calibration-compute-chain.json`.
Discard requests use the source's 2D or 3D operation and the caller's explicit
eye selector. After acknowledgment, the workflow records the discard and
marks its point inventory unknown rather than assuming whether an individual
eye or every sample at that point was removed. Its `points` list is an
acknowledged collection history, not an authoritative device inventory.
Compute is forwarded even when that history is empty; the device decides
whether its current calibration data is sufficient.
Its per-eye result retains the uninterpreted device value. For protocol
versions at least `0x10008`, the Windows platform service maps a successful
1071 response to output value 1 for raw 1, 2 for raw 2, and 3 for every other
raw value. `CalibrationResult.platform_per_eye_result` exposes that mapping
without enforcing the separate protocol gate; it does not identify either eye
or report calibration quality. The original mapping instructions matched 1,008
synthetic inputs; see `evidence/calibration-per-eye-result.json` and REA
Evidence `ev_1003a39da05447073a861a641412e627119513662d74847fefa64c7b04a20531`.
This isolated comparison does not test the full service or a headset.
`COMPLETE` means the
sequence was acknowledged, not that calibration quality or persistence has
been established. Polling and target presentation remain the caller's
responsibility. The workflow has been exercised with synthetic fragmented
responses; no hardware calibration has been run.

`EyeSession.calibrate` routes explicitly requested calibration commands through
the same request-ID broker as stream setup and dispatches matching responses to
the calibration lifecycle. Timeout or uncertain write marks calibration state
uncertain. This integration is tested with synthetic responses, not a device;
calling it on a real link can change device calibration and is not an automatic
part of startup.

`CalibrationArchive` saves opaque data in our versioned JSON format with a
device identity and SHA-256. Loading rejects mismatched identity/checksum and
oversized data; saving refuses replacement. Identity must come from the actual
device, not an invented generic headset label. The internal optical model is
not decoded, and no persistent calibration operation has been run on hardware.
Firmware/profile binding and the original calibration UI/quality guidance
remain unfinished.

## Transport and request lifetime

`tobii_protocol.py` independently decodes the 24-byte inner header. The fifth
word is device status, not a reserved zero. Nonempty payloads require the
source's zero two-byte prefix. Fragmentation, bounded buffering and explicit
truncation checks are implemented. Across 500 fragmented synthetic messages,
all header fields and bodies match the original parser at VA418ca0.

Extended stream subscription/unsubscription (1220/1230) support the implemented
wearable (0x505) and image (0x50b) decoders. All 400 tested requests match the
original builders. The device must still authorize/support the requested stream.
See `evidence/tobii-protocol-conformance.json`.

`RequestBroker` bounds pending requests and handles out-of-order replies,
timeouts, local cancellation, duplicate/stale replies and disconnect retirement.
IDs are never reused in one broker. This is our single-threaded host policy,
not a claim that every original service scheduling behavior has been replicated.

`usb_transport.py` provides a Linux x86-64 usbfs bulk backend. It opens only an
explicit `/dev/bus/usb/BBB/DDD`, rechecks the descriptor for 2104:020f, claims
interface 0, and uses endpoints IN83/OUT05 with finite deadlines. It releases
the interface on close. It supports the reference's bounded read-only device
information control request; it does not detach drivers, reset devices, or issue
initialization or firmware requests. Mock tests and a compiled comparison
against the local Linux UAPI header verify the syscall structure and ioctl ABI.
No physical device has been opened by this backend.

`tobii_link.py` connects this transport contract to request correlation and
unsolicited events. Both incoming and outgoing outer USB length conventions
must be selected explicitly. Malformed input or uncertain write failure closes
the link and retires pending work. Short writes are never retried automatically.
The reference's outer length ambiguity still needs a capture; inner-parser
conformance does not resolve it. Protocol negotiation, authentication, firmware
gating, full cold-start controls and reconnect initialization remain unfinished.

`eye_session.py` retains a ReVision-profile protocol-upgrade, unit information,
challenge, authorization, image and wearable subscriptions, feature-lock and
reverse-order unsubscribe lifecycle over that link. Stream selection is
explicit and defaults to both implemented streams. Acknowledgments do not
establish that firmware actually supplies valid events. The unit-information and feature-lock serializers
match 200 source-executed command cases.
The platform-service profile instead performs the Windows PPU check before
metadata and scopes camera authorization to the limited-image subscription.
Wearable-only acquisition does not perform that image-access exchange. See
[the current startup sequence](eye-usb-protocol.md) and its original-instruction
comparisons for the profile-specific order and failure cleanup.
Its streaming state means subscription was acknowledged, not that images have
arrived. Both profiles decode the protocol upgrade and challenge scalar fields with
wire tag 2. VA 0x410050 returns internal schema ID 1. The original Windows
dispatcher at 0x415a00 selects the tag-2 uint32 reader for this schema.
The same mapping applies to per-eye calibration results and enabled-eye
queries. The connected Vive Pro Eye returned a tag-2 four-byte field during
startup. Its first trial stopped at the old Linux decoder before publishing gaze.
Windows response comparisons

## Measurement conversion and buffering

`verbose_from_htc_callback` translates the distinct 64-bit HTC callback view
at VA7dd0..7f26: both eyes, combined origin/direction/validity, and tracking
improvements. All 200 output bytes match 1,000 original-instruction cases.
The routine clears combined diameter/openness/position validity and leaves
their values and convergence fields untouched. Default-zero initialization
therefore leaves convergence invalid; it must not be presented as a measured
zero-distance result.

The Tobii callback separately carries a convergence validity flag and value.
When wearable fields 28 and 29 are both present, the composed decoder
exposes them as `WearableConvergence` with their source timestamp, and the
eye runtime retains the latest observation as `latest_convergence`. The
launcher can request those fields with `--include-convergence`; the optional
console's `convergence` command displays the observation. The live diagnostics
socket and offline wearable capture readout expose `wearable_convergence`
with the device validity flag, unscaled value and source timestamp. A missing
field produces JSON null. A complete sample marked invalid retains the
reported value for inspection. The capture readout also includes the
combined gaze vector and its per-component validity mask. This does not put
the value into the SRanipal combined-eye fields, matching the observed HTC
conversion. Field support, units, freshness and live device behavior remain
unverified, and the additional subscription fields are opt-in.

`sample_from_htc_callback` also reproduces the metadata stores: uint32 at +10
and uint32 at +8 divided by 1000, checked in another 1,000 cases. It does not
reinterpret the platform service's separate 64-bit clock. See
`evidence/eye-measurement-conformance.json`.

The Tobii stream-engine export `tobii_system_clock` uses Windows
`QueryPerformanceCounter` scaled to microseconds. The HTC camera packs the
clock into two 20-bit words, and the SDK reconstructs the low 40 bits. The
split/join and counter scaling match isolated original instructions across
1,009 and 1,000 cases respectively; see
`evidence/clock-encoding-conformance.json`. The native bridge reads this clock through
camera property 16 when either hosted eye SDK version is initialized.
ViveSR_Client.dll RVA 0x6230 sends a 22-byte command 19 request with type 4
and reads eight bytes after the status. The Linux host encodes its service
clock as two 20-bit words and the SDK joins them. A standalone frame producer
uses Linux monotonic microseconds directly. Linux uses its own epoch, and the
bridge preserves caller output on failure.
This does not establish device-clock synchronization or image association.

`time_sync.py` implements the engine's offset estimator: it ignores exchanges
over 6 ms, retains the latest ten accepted samples and chooses a delay-weighted
offset from recent samples. Its acceptance decisions and offsets match the
isolated original estimator across 2,004 synthetic exchanges; only the
transport exchange was stubbed. See
`evidence/time-sync-estimator-conformance.json`. Negative, non-monotonic and
overflow-prone clock inputs are rejected explicitly.

The inspected engine's exchange constructs a type-9, subtype-22 request and
serializes it in the `TPRP` envelope used by its platform-service connection.
That is evidence for the engine-to-service boundary, not by itself a device
USB command. The service's ctrl1 path instead uses a vendor/interface control
read (`c1 46`, value 1, index 0, eight bytes), returning an unmodified
little-endian 64-bit value. The original selects ctrl1 following a capability
probe. The
control setup and pass-through match isolated original instructions for 200
successful synthetic cases and one failure, with USB stubbed; see
`evidence/tracker-clock-control-conformance.json`.

The alternative legacy path sends a 22-byte USB OUT query followed by an IN
response and converts its seconds and microseconds fields. Its request,
conversion, and failure paths match isolated original instructions on 1,000
synthetic responses and two transfer failures; see
`evidence/legacy-tracker-clock-conformance.json`. Neither path has been tested
on the device, and the legacy OUT operation must be explicitly invoked.

`EyeSession.synchronize_ctrl1_clock` and `synchronize_legacy_clock` explicitly
sample the selected path and feed the estimator with Linux monotonic
timestamps. The launcher can now opt into `--clock-method auto`: it probes
the ctrl1 IN request once before channel startup and selects ctrl1 on success.
The optional `--unit-serial` checks the unit-information serial before the
authorization challenge; a supplied calibration restore serial is used as the
same constraint. `--hid-node auto --hid-sysfs PORT` selects a single HTC HID
at an exact sysfs USB topology. Sysfs selection and serial equality do not
prove that the two interfaces belong to the same physical headset, and the
checks remain unverified against real devices.
Known unsupported-request errors select legacy; other errors abort the probe
rather than potentially sending a legacy OUT after a disconnect. The source
service falls back after any failed probe, so this is a deliberate narrower
error policy. Its selection block was executed for both paths; see
`evidence/clock-method-selection.json`. The legacy method includes an OUT
request. Actual device units, hardware behavior and
application of the resulting offset to live output remain unverified.
An expired budget before a bulk read is submitted produces an empty poll, and
a ctrl1 synchronization request that expires before its single read is
submitted is deferred. This prevents a scheduling race from closing the eye
session. The two-transfer legacy path does not get the same treatment because
its OUT request may already have reached the device.
If a response deadline expires during broker acceptance, the session now
receives the expired request explicitly. A handshake timeout fails the
session; a calibration timeout marks that operation uncertain while preserving
the tracking stream. A later calibration deadline check has the same
uncertainty behavior. These are host lifecycle policies covered by simulated
timing tests, not claims about the original service's scheduling.
`decode_timed_htc_sample` can apply an accepted
offset to a complete wearable event, using the provisional service-to-HTC
layout; it rejects calls before an offset exists. Simulated tests do not
establish device synchronization or live timing accuracy.

The inspected SDK's `SRanipal_UpdateTimeSync` forwards boolean parameter 15
to the eye module (REA Evidence
`ev_bd6e86f63a1f6b793cf168788556ef306a94a818482c5dea107f59f597bd9d6c`).
The module's boolean setter at EyeCameraModule.dll VA `0x1800040c0` forwards
parameter 15 via its device virtual interface. The Vive Eye device method at
VA `0x18000a4b0` calls `tobii_device_process_callbacks` and
`tobii_update_timesync` in a bounded retry loop (REA Evidence
`ev_821d08e26ae9d143515ce62a6372d3e957195fdec77d8a403a0627bb1f01deb0`).
Hosted clients use the camera module connection. Standalone clients can use
the `--time-sync-api` socket. Both request a sample on the service thread.
Requests expiring before dispatch are discarded. A sample already in flight
can still complete after the caller's timeout. Static
analysis and simulated tests do not establish live clock accuracy.

Static SDK inspection found that `LaunchEyeCalibration` looks for an existing
calibration process, locates the installed `EyeCalibration.exe`, launches it,
waits for completion, and returns its exit code (REA Evidence
`ev_20ce3d4ab14ad1b3f8a52763a1caf963b4508c5f175a636e4b84510ca293b3af`).
The separate `CreateRuntimeConnection` export calls ViveSR context functions
(REA Evidence `ev_993b14b1d1477ebc5ea25e2f74706c2341dfa2ff1ad1902cba0915574b83ae16`).
The native connection implementation is described at the end of this file. The context-creation policy is now
independently reproduced in `runtime_connection.RuntimeConnection`, with an
explicit backend contract. Its original query always runs; a successful query
skips creation only when the SDK's prior-create flag is set. Creation receives
an empty name and option zero, returns its actual error, and sets the flag only
on success. A failure does not erase a previously set flag. The supplied
`ViveSR_Client.dll`'s `ViveSR_GetContextInfo` checks only whether its local
context pointer exists (zero result when present, minus one when absent); it
does not establish that the runtime or a device is healthy.

`evidence/runtime-connection-conformance.json` records 1,200 sequences against
each of the MSI and consumer SDK builds, comparing original return values,
flag updates, dependency calls and arguments. Another 1,006 comparisons execute
the original client pointer-presence check. The SDK's context query/creation
dependencies are mocked in the export comparisons; no original Windows IPC or
process startup executes. The current native build connects to the Linux backend described below. A frame-presence check
or unconditional success would not implement that contract. Calibration launch
integration and the reference context lifecycle remain open.

The client backend investigation (REA evidence
`ev_70ee9b78537c578cf1ce70e087cb88f29c8a9eac5956ed62262c5d1eec45abfe`)
shows registry configuration for `PortMaster`, `PortAlive` and `ModuleFileName`,
a runtime-process check/possible launch, port discovery and separate request
and alive objects. Its request path calls `nn_send` and waits for response
records indexed by the request sequence (evidence
`ev_83350a4701170543ee0669e269133d4da5be24d2a3d0d49d07f181f6eff6a557`).
These are static observations; decompiler return expressions for this large
function are unreliable, and neither its timing nor complete error/cleanup
behavior is established yet.

`runtime_protocol` independently serializes the 14-byte little-endian header
as uint32 process ID followed by five uint16 values: sequence, command and
three currently unlabeled fields. The source helper at `0x1800028c0` builds
two identical copies; callers select the second copy. All 28 bytes plus the
untouched trailing canary match in 1,000 cases. Original sequence increment
instructions match another 1,006 cases, including signed-boundary crossings
and rollover through zero. This sequence namespace is separate from Tobii's
32-bit USB request IDs.

The context-registration call site selects command 1 and zero for all three
unlabeled fields, copies the 14-byte header, then appends the client DLL's
ProductVersion bytes without a NUL. Its version getter falls back to
`unknown_version`. The Linux serializer takes an explicit replacement-client
version and imposes a 128-byte ASCII bound; that bound is project policy.
The isolated instruction comparisons cover header and sequence arithmetic. The following interoperability check exercises the registration and module exchanges using complete client DLLs.

The original Windows SDK client can register with the Linux host under Wine.
A Winelib probe runs with the process name the client looks for, and points
the isolated Wine registry's `PortMaster` and `PortAlive` string values at
the host. Choose two free loopback ports between 1000 and 9999 for this
Windows client. Its connection helper checks that range at RVA 0x1240.
Linux-native clients support the wider TCP port range.

The probe calls the shipped SDK exports for registration, Lip v2 startup,
status, frame reads and release. The original Windows DLLs handle serialization and
transport. For a fresh lip-only session the SDK queries module handle zero
for status; the Linux host assigns zero to the first created module. The
report in `evidence/windows-runtime-peer.json` records the request headers
and SDK results. The test publishes synthetic Lip v2 frames. Both SDK builds read the sequence,
timestamp, 60 weights and 320,000 preview bytes. The SDK receives status 13
for an absent frame or a requested preview missing from the frame.

In the same Wine session the original Eye v2 SDK takes its camera-only route.
It reads the 200-byte camera measurement, then the sequence and timestamp.
The probe checks gaze X, metadata and preservation of a caller expression
field. It also calls the original ViveSR transport directly for predictor
modules 12 and 14. Six legacy floats, all 20,000 stereo pixels and all 30
v2 floats match distinct synthetic patterns. These direct calls cover the
transport independently of the Windows SDK's headset identity check.

The eye service appends the 30 v2 prediction floats to publications carrying
the image API payload, after the legacy floats and stereo image. The rebuilt
native SDK and Python reader also accept the earlier layout. A request for
the v2 prediction vector on an older publication returns status 13. The host
reads all fields of one multi-data request from the same publication. For the SDK's two-part eye poll, the camera measurement and the immediately
following metadata or linked prediction read share that publication. If it
exceeds the 500 ms freshness limit before the second request, the host returns
status 13. Other reads continue to use the latest publication.

Both Windows SDK builds set the running Linux eye filter to 0.5 and observed
a synthetic gaze X step from 0.25 toward 0.75 produce 0.30772346. Setting
sensitivity to 1 returned the next input directly. The calibration-needed
query reported status 13 before the first sample, then false and true for
two pupil positions. The SDK reconstructed a fixed 40-bit microsecond clock
from the Linux host's two words. The probe deliberately replaced the published
frame between the SDK's camera and timestamp requests. Each poll retained the
sequence number of its camera measurement.

The Linux host also handles `ViveSR_GetMultiDataSize` for its supported eye
and lip output fields. In the original client at RVA 0x5890, command 18
uses the same 24-byte descriptors as a frame read and copies the eight-byte
length at offset 8 back into each caller descriptor. The reply contains the
descriptors alone after sequence and status. Both client builds verified
the legacy and v2 eye predictor sizes after module initialization and before
start, without a producer read. A legacy lip trial also used the original
`GetLipData` export to recover all 27 weights, the frame sequence, timestamp
and all 320,000 preview bytes from a synthetic Linux publication.

Both Windows builds returned 1025 from `EyeCalibration_Initial` with eye
tracking enabled in the isolated Wine profile. The probe observed no host
request from that call. In the SDK at RVA 0x9140, the configuration check
precedes the call to `VerifyInternalOnlyAPI` and the early return of 1025.

The probe separately exercises the original ViveSR structure-property
exports against the Linux camera module. The Linux calibration controller and
dispatcher receive an IPD, start, clear, two point submissions, compute and
stop. A synthetic session records the device opcodes and converted coordinates.
A 62.5 mm IPD gives lens X coordinates of +31.25 and −31.25 mm. An SDK point
of (0.25, −0.5, 1) m becomes (−250, −500, 1000) mm. Injected device status `0x20000508`
on the first point reaches the Windows caller as 1026. The next explicit
submission succeeds. Each result can be consumed once. The test selects the
no-local-profile stop policy and then releases the handle. Physical device
acceptance, resulting gaze accuracy and the Windows calibration UI remain
unverified.

Both SDK builds also kept Lip v1 and v2 initialized while polling the
same Linux facial producer. The test passed 28 synthetic camera frames through
the normal presence gate before changing the image. On three subsequent
frames, the SDKs returned all 27 legacy and 60 v2 inferred weights bit-for-bit,
matching sequences and timestamps, and identical 320,000-byte previews in
the selected swapped-half order. This verifies model-to-client delivery.
The images are synthetic, so the comparison measures neither expression
accuracy nor camera behavior.

The eye inference trial starts with two synthetic 100×100 camera planes per
frame. It advances both predictor histories through 32 warm-up samples, then
checks three changing images. Each Windows ViveSR transport reads all six
legacy values and 20,000 stereo pixels, and all 30 v2 values. With
`--eye-reference /path/to/EyePredictionModule.dll`, the verifier independently
runs the two original postprocessing kernels on the Linux model's five raw
outputs and checks every float bit on all 35 samples. The sensor inputs are
synthetic and this comparison uses the Linux neural-network implementation
for both sides. The original DLL is a verification input only.

The registration client can now send the encoded request over an injected,
exclusively owned channel and consume messages delivered at the receive
callback boundary. In the supplied ViveSR client, RVA 0x3120 reads a signed
16-bit sequence and copies the remaining bytes. RVA 0x30d0 returns the first
signed 32-bit word of the selected payload. Registration compares the 16 wire
bits, including sequence zero after rollover. A matched error reaches the SDK
connection policy. A late or malformed matched response invalidates the local
channel. The absolute deadline and invalidation policy are Linux design
choices. Simulations cover unrelated replies, signed status, repeat connection
after success and ambiguous failures. Master and alive socket setup and the
native SDK export still require integration.

When the service runs with `--calibration-api`, the separate
`sranipal-linux-calibrate` client can send explicitly chosen commands and
inspect results. It does not display VR targets. `point X Y Z` uses HTC SDK
coordinates, which the dispatcher converts to device coordinates. Lost
mutation responses are reported as uncertain and never automatically retried.
The `--handle` option reconnects to a known existing control handle; an
unknown handle after a lost initialization response may require service-side
reconciliation. No real calibration is established by these interfaces.

For an uncertain calibration, the manual client offers `reconcile active` or
`reconcile inactive` only as an explicit operator attestation after independent
verification. The request is serialized on the service thread and changes the
host state without sending a USB command or claiming to query the device. The
outcome is labeled `reconciled`, not a device acknowledgment. Choosing the wrong
state can lead to incorrect subsequent operations; the observed notification
alone is not yet verified as sufficient evidence. This is a recovery escape
hatch, not the missing automatic reconciliation or a Windows-compatible API.

`eye_runtime.py` connects session events to model inference and SDK frame
publication. The default uses the HTC camera buffer. Callers can override image association.
The session routes subscribed image and wearable events to that pipeline;
other unsolicited notifications are retained in a bounded diagnostics queue
(`drain_auxiliary_events`) instead of being misinterpreted as eye frames. The
queue has count and byte limits and exposes an overflow counter. This is a
host-side compatibility measure, not an implementation of those unknown
notifications' original semantics.
By default, the wearable adapter requires the complete selected measurement
profile. `--allow-partial-measurements` instead permits missing measurement
fields while clearing the corresponding per-eye and combined-gaze validity
bits. Timestamp and frame-header fields are still required, and duplicate
fields are rejected. The remaining zero-filled slots must not be treated as
measured values; in particular, the SDK's improvement list cannot express
whether its source fields were absent. This is a conservative host policy,
tested with synthetic packets; source subscription behavior and hardware
handling of partial samples remain unverified.
For partial samples, one supplied pupil position inside the reference bounds
is sufficient for the SDK to report that calibration is not needed. Reporting
calibration needed requires both positions to be present and outside the open
interval. If a missing eye could change the result, the native API reports
data-not-found and preserves the caller's output.
`matching-frame-id` bounds pending frames, rejects image pairs with different
IDs and does not publish duplicates within the bounded history. Its optional
`--max-match-age` also expires pending images, measurements, and completed-ID
history by host arrival time, including the older individual eye image. This
prevents an arbitrarily old pending sample from matching a later reused ID;
the time limit is a host policy, not a verified device synchronization rule.
`latest-image`
retains the latest complete pair and processes it on each wearable sample,
without requiring frame-ID equality. The latter approximates the original
camera process, which calls its measurement getter and reads a separate global
image buffer populated by the image callback; see
`evidence/eye-image-policy.json`. Exact scheduling, locking, startup behavior
and correspondence of the two streams remain unverified.
For `latest-image`, the optional `--max-image-age` limits how long a completed
pair can be reused, measured from host receipt; when it expires, further gaze
samples cannot refresh the native frame until another pair arrives. The
expiry count is exposed by the runtime. With this option the service also
expires each pending eye image before pairing and measures the resulting pair
from its oldest host arrival, preventing two successive age windows from
making one eye appear fresh. This is a host policy, not a recovered Windows
timeout; receipt time does not establish capture synchronization. Without the
option, prior behavior is preserved.
Synthetic encoded events reach the model and SDK output in tests. Equal frame
IDs across the two streams have not been established as a device invariant,
and this path does not demonstrate live tracking or tracking quality.

For this experimental path, `EyeSession` accepts `stream_fields` and exposes
`EYE_RUNTIME_FIELDS`, the minimum currently required field IDs for streams
0x508 and 0x505. The session sends those lists only when the caller explicitly
selects them; an empty list continues to be transmitted unchanged, with its
device semantics unknown. The new lists match the original service's request
serializer in isolated tests, but whether the headset accepts or supplies
every requested field remains unverified. Select the profile with
`streams=HTC_EYE_STREAMS, stream_fields=EYE_RUNTIME_FIELDS` when constructing
the session. This does not itself start or open a device.

The source USB tracker's subscription stubs for wearable selector 6 and
limited-image selector 12 call a common method that passes a null field pointer
and count zero to the opcode-1220 builder. The selectors map to stream IDs
0x505 and 0x508. The stubs were checked statically and the original argument
setup plus serialization matched 200 synthetic requests; see
`evidence/subscription-profile-conformance.json` and REA Evidence
`ev_802d99b24a13d82ab20868def51a1be0a3246ee18a46a6b90587ba8ffb13b7f9`.
The launcher exposes this as `--subscription-fields service-empty`; the
standalone CLI retains its default `explicit`. The shipped user unit and first
hardware trial select `service-empty` and accept partial measurements with
per-field SDK validity. An empty
request is not proof that the device sends every field or supports this
profile. It cannot be combined with `--include-convergence`, which explicitly
requests additional fields. Firmware behavior, callback completeness and
physical tracking remain unverified.

`eye_service.py` provides an experimental synchronous pump over an already
constructed session. The caller explicitly supplies the clock method, sync
interval and can override image association. `start()` begins the handshake; `step()`
advances it, samples the selected clock and processes events; `stop()` starts
acknowledged unsubscribe, and subsequent `step()` calls finish shutdown.
The launcher subscribes to wearable gaze (0x505) before limited images (0x508),
following the two startup calls recorded in `evidence/eye-camera-startup-imports.json`.
The optional foveated stream follows both. Once the limited-image subscription is acknowledged,
the default HTC image buffer can assemble stereo pairs while later startup
requests or clock synchronization are pending. The integration test sends one
eye before the final startup acknowledgment and the other after synchronization. Only a later wearable event with an accepted
offset can publish a timed SDK frame. The legacy clock
method sends a USB OUT request. Injected clocks must use the same monotonic
epoch, and neither timing policy nor real-device operation has been verified.
`tests/test_eye_service_integration.py` exercises a synthetic end-to-end
session over a fake USB transport: channel open, fragmented handshake
responses, clock sampling, fragmented image and wearable events, the bundled
model, the native v2 getter, and acknowledged unsubscribe/channel close. This
checks that these pieces compose; it does not establish the correctness of
the assumed stream association or live device behavior.

`sranipal-linux-eye-service` (or `python -m sranipal_linux.eye_service_cli`)
is an experimental launcher for an explicitly selected Tobii USB node. It
requires explicit channel, information-query method, response profile, clock
method and synchronization interval. Image association defaults to `htc-buffer`. The query information
method and legacy clock method issue OUT control requests with device-side
behavior not yet verified; opening the channel also issues an OUT request.
The launcher can optionally start an HTC HID keepalive worker when an explicit
`--hid-node` is supplied; `--hid-request-status` additionally sends the initial
status request. HID serial selection, packet acceptance and cold-start behavior
remain unverified. It validates the selected device-info profile, attempts an
acknowledged unsubscribe on normal shutdown, and uses immediate cleanup when
startup or communication fails. `--help` does not access a device.

`eye_mailbox.py` reproduces the serialized callback ring, worker staging and
consumer transitions. It stages the latest notified sample when the mailbox
is available, preserves an unread staged sample, and clears notifications even
when publication is blocked. Consumption changes state to requesting more data.
Stopped consumption returns 1031; absent data returns 13. Across 5,000 mixed
operations, every measurement slot, metadata value and control state matches
the original callback, numeric worker block and getter. Concurrent scheduling
and periodic logging are excluded. See `evidence/eye-mailbox-conformance.json`.

This path does not establish nearest-timestamp image matching. The 32-bit
platform callback layout and 64-bit HTC input view remain separate boundaries;
their headers and clock epochs must not be joined by a blind byte shift.

## Standalone readout

From this package directory:

```sh
PYTHONPATH=src python -m sranipal_linux.readout capture.bin --format service
PYTHONPATH=src python -m sranipal_linux.readout bulk-in.bin --format usb --length-mode total
PYTHONPATH=src python -m sranipal_linux.readout htc-records.bin --format htc-callback
```

These commands read regular capture files and emit JSON lines. They never open
devices. Inner wearable events expose per-eye measurements, the unconverted
source timestamp, and all decoded numeric field IDs. Fixed 252-byte HTC
callback captures expose the full recovered verbose view and original metadata
conversion. A non-finite per-eye scalar or vector component in a callback
capture appears as JSON `null`. The validity mask is preserved even if it
disagrees with the value. Finite components and subsequent frames remain
available. The Linux live frame transport still requires finite payloads.
Unknown clock units stay explicit. Expressions are omitted because
these inputs do not contain the prediction model's output.

The full public SDK inventory is in `evidence/sdk-api-inventory.json`: 25 exports.
Its implementation flags are historical; `evidence/sdk-linux-export-audit.json`
lists all 25 Windows export names in the Linux build. Individual call behavior
is covered by the per-feature comparisons. The MSI calibration tool's
SDK reports version 1.3.0.8; the separate consumer SDK reports 1.3.2.0. Their
entire `.text` sections have the same SHA-256, despite distinct file hashes.
The expression projection was independently checked against both artifacts on
500 frames each. This does not imply identical data/resources or complete SDK
behavioral compatibility.

A fresh-process check compares 40 SDK calls against the complete installer
SDK and consumer SDK DLLs under x64 Wine and compares their return codes and
output-buffer changes with the Linux library. With no client connection,
`SRanipal_GetSystemTime` returned -2 and wrote a zero timestamp in that run.
In both Windows builds, seeding the two local stack words changed the returned
timestamp without changing the status. Linux always writes zero in this cold
state so it cannot expose uninitialized memory.
The six other tested pointer-output getters preserve their buffers, as do
`GetStatus` calls for module arguments 0 through 3. The captures and DLL hashes
are in `evidence/sdk-cold-queries.json`. Both SDKs return -2 for an explicit
clock update without a client connection. The Linux standalone client requires
an initialized eye module before requesting a sample from its local clock
service. The comparison also covers sensitivity inputs from -0.5 to 1.5,
a null status pointer, and the legacy eye/image query with empty image and
prediction pointers. With the calibration module unavailable, release and a
start command return 1025. Last-error polling returns true and preserves the
caller’s output. With a live camera module, polling an invalid handle writes
1025, while polling a pending command writes 13 and returns false.
Before initialization both callback versions return -2 for registration and
removal, including when given a null callback. Both reference builds accept
release selectors 0 through 4 in this state. At RVA 0x7a50 the selector-4 path
disables Boolean parameter 0 of a separate module; initialization at RVA
0x72a0 creates module type 13 and enables the same parameter. The factory name table in the installer's `ViveSR_API.dll` (RVA 0x15670,
indexed by the module type at RVA 0xa763) identifies type 13 as
`FacialDriverModule`. The installer payload lacks `FacialDriverModule.dll`.
The factory lookup at RVA 0xa8ec returns -1 if the export is unavailable.
The hosted Linux SDK now requests type 13, initializes its handle, and sets
Boolean parameter 0. Release disables that parameter. A simulated capable peer
exercises this lifecycle. The supplied Linux host reports the missing factory.
Lower-face tracking uses camera type 9 and predictor types 10 and 15.

The bridge now exposes the older `GetEyeData` as a 216-byte prefix of its v2
eye frame. The supplied calibration application's managed `EyeData` layout
confirms the 216-byte size and field offsets through `Marshal.SizeOf` and
`Marshal.OffsetOf`; the reproducible check is in `tests/legacy-managed-abi`.
The managed artifact SHA-256 is
`44428ef98873c7fc2122173e8108fe138847821d03b3a8b3390f541d2afacf79`.
The bridge now tracks `Initial(0)` and `Initial(2)` independently, as the
original has separate initialization flags. The reference v1 and v2 getters pass the same output offset to the
measurement provider, and the v1 expression-assignment instructions match
the corresponding v2 prefix across 500 synthetic cases; see
`evidence/eye-sdk-legacy-projection-conformance.json`. The bridge reads the
same published v2 transport frame for both getters, so distinct original
provider modes, initialization/error ordering and live behavior remain
compatibility limitations rather than verified parity.

The legacy and v2 lip getters return NOT_INITIAL before checking a null output
pointer when their runtime or corresponding lip module is uninitialized; only
an initialized getter returns NULL_POINTER for that argument. This precedence
was verified in isolated early-return instructions for all four runtime/module
flag combinations in the supplied 1.3.0.8 and 1.3.2.0 SDKs; see
`evidence/sdk-lip-null-precedence.json`. The Linux bridge now follows that
precedence for its per-version initialization state. Its initialization
contract and non-null live data path remain separate and unverified.

`EyeCameraModule.dll` stores the gaze sensitivity as a shared double.
Finite values in [0,1) enable smoothing and reset all eighteen filters in
the addressed camera, including a repeated write of the same value. One or
a quiet NaN selects bypass and preserves that camera's histories. Out-of-range
numbers and infinities return an error. Both Windows SDKs round-tripped a
quiet NaN through the Linux host with its binary64 payload intact. A newly
constructed logical camera inherits the shared factor and starts with fresh
histories and smoothing bypassed. Identity-checked physical producer replacement
retains the existing hosted camera and its filter histories.
Camera property replay
`gaze_filter.py` translates the scalar filter and six three-component gaze
vectors. The scalar output and numeric state match isolated original
instructions for 8,000 finite synthetic samples at four sensitivity values; see
`evidence/gaze-filter-conformance.json`. All 18 vector outputs also match the
original's complete vector dispatch for 1,000 synthetic frames; see
`evidence/gaze-vector-filter-conformance.json`. `EyeRuntime` and `EyeService`
can apply the filter when both a `GazeSmoother` and explicit `gaze_clock` are
supplied. The original reads Windows CRT wall-clock ticks divided by 1,000.
The Linux host quantizes its monotonic clock to milliseconds. Cross-platform
live timing remains unmeasured. [Microsoft CRT clock](https://learn.microsoft.com/en-us/cpp/c-runtime-library/reference/clock)

The replay of both original camera Process routines matched the Linux
pipeline's four outputs on 56 successful staged reads, including repeated
images and unrelated measurement sequence numbers. On 40 failed polls the
original left all output buffers and filter histories untouched. The replay
models the imported OpenCV image join, the clock and the wait routine.
Camera processing replay

Without a hosted SDK context, the native `GetEyeParameter` and `SetEyeParameter`
exports communicate with an explicitly enabled
`EyeService.enable_parameter_api()` local socket for the continuous stream.
The service must have a `GazeSmoother` and an explicit clock; its setter resets
or bypasses filters according to the recovered rule. Requests require a
same-user peer, use a private runtime directory and receive an acknowledgment
only after the runtime applies the change. The native call returns
`DATA_NOT_FOUND` when the control server is unavailable. If a set call times
out, whether the server applied it is unknown; it is not retried. The managed
SDK's eight-byte parameter layout and the native-to-runtime path have been
tested, while the original's error ordering, clock and live device behavior
remain unverified. The service owns and closes the socket on teardown.

The native bridge also exposes v1 and v2 eye callback registration and
unregistration. Hosted callbacks subscribe to camera and predictor module
streams. Camera events dispatch camera metadata/gaze merged with cached
prediction values; predictor events only update those cached values. Identical
camera sequence/time values do not suppress a received camera event. The
standalone frame-reader extension still polls files every 8 ms. Duplicate
registrations are ignored; unregister and release wait for an in-flight
callback except when called by that callback itself. Release clears the
corresponding registration list. Callbacks must keep their function pointers
valid until unregistration or release returns. The Python host currently polls
latest module snapshots, so it can coalesce publications and replay its current
snapshot to a new subscriber. Native registration connects asynchronously and
does not yet reproduce original subscription error-return ordering. Controlled
subscription peers and original-instruction projection tests cover delivery;
physical callback cadence remains unverified.

The native `GetStatus` exposes the SDK's numeric ERROR/IDLE/WORKING values.
Without an IPC host, the Linux frame-reader extension reports WORKING for an initialized module with a
fresh validated transport frame, IDLE for a module not initialized while
another is active, and ERROR for an initialized module with no fresh frame.
It does not establish physical device state or tracking quality. The original
SDK maps internal status values 1 and 3 to IDLE, 2 to WORKING and others to
ERROR; that numeric mapping was checked across all signed 16-bit inputs in
`evidence/sdk-status-mapping.json`. Hosted status queries follow the module
record instead; the standalone frame policy does not reproduce the complete
original lifecycle.

`SRanipal_GetVersion` follows the reference pointer-output and success-return
contract, but returns the Linux implementation's own `0.1.0-linux` string.
The original's unchecked null pointer is handled as error 1004 instead. The
isolated source check is recorded in `evidence/sdk-version-conformance.json`.

The older `GetLipData` uses a separate v1 postprocessor at
`LPredictionModule.dll` VA `0x180002850`. Its 27 copied output floats and
numeric state match isolated source instructions on 4,540 synthetic frames;
see `evidence/lip-v1-postprocess-conformance.json`. `LipTrackerV1` uses this
translation and publishes a separate v1 transport frame, which the native
getter reads after `Initial(1)`. The source writes one additional float past
the allocated 27-float output; the translation uses a private extra slot and
does not include that value in the published data. Real camera images,
legacy-client ABI behavior and live tracking remain unverified.

The native bridge provides an experimental `GetEyeDataAndImage` when the eye
service hosts SDK clients via `--runtime-ports`, or when a standalone service
uses `--eye-image-api`. The service publishes a 200×100
packed image, the pre-expression measured verbose data and six processed
prediction floats in the same frame file. The caller passes a legacy eye-data
pointer, a pointer to an image-buffer pointer (20,000 bytes), and a pointer to
a six-float-buffer pointer. The SDK export reads those buffers indirectly in
the supplied DLL. Missing auxiliary data returns `DATA_NOT_FOUND`; null
pointers return a null-pointer error. The selected image association policy,
buffer layout, timing, original error ordering and live device behavior remain
unverified. Synthetic tests cover the native call and frame consistency.

The installer SDK reads verbose measurements from the eye camera at RVA
0x93ae, then requests sequence, timestamp, six values and image from the
legacy predictor at RVA 0x9411. On a hosted camera-only session the Linux
getter returns the available verbose measurements and reports DATA_NOT_FOUND
for the absent predictor, preserving the caller’s remaining outputs. This is
the Linux failure policy. The successful six-float copy and no-user assignment
at RVAs 0x9421–0x944f were independently checked on 500 inputs in each of the
installer and VRCFaceTracking consumer SDKs.

The Vive Pro Eye device's `IsUserNeedCalibration` is a heuristic over the
vertical pupil-position floats in the latest-indexed staged mailbox slot: it
returns false if either float is strictly between the binary32 values 0.35 and
0.65. It does not check validity bits or whether the slot is fresh. The
independent mailbox implements this behavior, including its stale-slot edge
case, and matches 3,000 isolated original-instruction cases; see
`evidence/eye-mailbox-conformance.json`. The eye runtime now feeds decoded
measurements into the mailbox, and the native `IsUserNeedCalibration` export
can query it through the optional local parameter server enabled with
`--enable-parameter-api`. The bridge returns data-unavailable before the first
measurement or when the server is unavailable. An optional
`--max-measurement-age SECONDS` also makes the bridge
return data-unavailable when the latest measurement has aged past that limit,
or when the host monotonic clock moves backwards or is invalid. A new sample
restores availability. The age is measured on arrival at the runtime, not
from the device timestamp; this is an opt-in Linux policy, not recovered
Windows behavior. With no limit the previous behavior is retained. This limit
applies to calibration-needed status, not general frame freshness.
Unlike the original concurrent
worker, the event pump stages and consumes each measurement serially. This
integration is tested with synthetic events and does not establish calibration
quality or live hardware behavior.

An embedding application can start a user-directed calibration with
`EyeService.begin_calibration()` after streaming begins. The returned
workflow accepts target points and compute/stop requests between calls to
`EyeService.step()`, which routes acknowledgments and advances its state.
The application remains responsible for displaying targets and deciding
when to collect them. Graceful service stop refuses to unsubscribe while
calibration is active, pending, or uncertain. Immediate close or transport
failure during an unfinished workflow marks its outcome uncertain; it does
not roll back a command that may have reached the device. A synthetic test
exercises fragmented replies, rejected and accepted points, per-eye results,
and orderly stop through the service and request broker. Real calibration,
the target UI and hardware behavior remain unverified.

The eye-service launcher also offers an explicit `--calibration-console`
text interface. Once streaming, `start` begins the workflow; `point X Y [Z]
eyes=1|2|3` submits a target after the user has arranged to present it.
`point-eyes X Y eyes=1|2|3` collects a 2D point and reports the device's
numeric per-eye result, including when both eyes were selected.
`discard X Y [Z] eyes=1|2|3` requests removal. `compute`, `compute-apply`, or
`compute-eyes` requests calculation, and `stop` ends the
workflow. `status` and `help` are read-only. Replies are reported only after
the service processes an acknowledgment. Coordinates remain in the source
device's units: this interface does not generate targets, know the headset
coordinate system, or provide a visual calibration environment. Stopping the
launcher while calibration is unfinished can leave device state uncertain.
Use of this console with a physical device has not been validated.

The console additionally supports explicit `retrieve PATH` and `apply PATH`
maintenance requests while calibration is idle. `clear` is available during
an active calibration workflow. Retrieval saves the
acknowledged opaque blob to a new private archive; apply loads an archive only
when its recorded serial matches the unit-information response. A file-write
failure is reported separately from the device's reply and does not stop the
stream. Apply and clear can change device calibration and are never sent
automatically. Serial matching does not establish firmware or optical-model
compatibility. Synthetic tests cover acknowledgment, identity mismatch,
archive permissions and a competing file creation; no device was commanded.

The supplied calibration app's managed `CommandType` enum identifies HTC SDK
commands 7 through 12 as set lens, start, clear, collect 3D, compute-and-apply,
and stop. The native SDK packs a handle plus three floats for commands 7 and
10; other commands carry a handle. This is a distinct HTC API boundary. The
bundled Tobii platform service's named compute-and-apply handler calls the
opcode-1070 builder in its concrete USB tracker branch. The stream-engine
export of the same name sends a type-9 service request with operand 16. These
source anchors and their artifact hashes are checked in
`evidence/calibration-compute-chain.json`. Isolated execution also confirms
that the service's type-9 dispatch reaches its context dispatcher and that
context value 16 reaches the named handler. A separate registration path
initializes that context from a registration argument; it is not established
that the later request operand directly supplies this value. The connection
between engine registration and that context, and the device's application and
persistence of the calibration, are not verified.
The workflow's `compute_and_apply()` and console's `compute-apply` issue that
single opcode-1070 request, without adding a separate blob-apply transaction.
The managed enum values are checked by `legacy-managed-abi` against the
supplied assembly.

For HTC SDK command 10, `EyeCameraModule.dll` converts a three-component
target before passing it to the device layer: it negates X, then multiplies
each binary32 component by 1000. `calibration_point_from_htc` implements this
boundary and `CalibrationWorkflow.collect_htc` applies it before collecting.
The existing `collect` method and console continue to accept device-side
coordinates. The arithmetic matches 1,003 inputs executed against the isolated
original instruction sequence; see `evidence/htc-calibration-point.json`.
This does not establish the headset's physical coordinate frame, target
visibility, calibration accuracy, or complete native SDK calibration support.
The original device layer also admits one queued command at a time and returns
0x3f9 when that slot is occupied; its reply retrieval returns 13 while no reply
is available. Reproducing the SDK handle and asynchronous result interface
remains unfinished.

`EyeService.enable_calibration_dispatcher()` creates a thread-safe mailbox for
HTC command IDs 7–12. Client threads submit commands; the service's `step`
performs the device request and later correlates its acknowledgment. The
mailbox retains the raw device status and distinguishes local rejection,
unsent cancellation, and uncertain outcomes; it never invents Windows error
codes or retries an ambiguous write. It allows one command or unread result
at a time, which is deliberately stricter than the original's separate command
and result slots. It owns calibration exclusively and graceful shutdown refuses
queued or active calibration. This is a Python building block, not yet a
native handle API, calibration UI, or hardware-verified implementation.

The optional `--calibration-api` launcher flag enables a private same-user
Unix socket once the eye service is streaming. It exposes a project-specific
handle, command and result protocol backed by the mailbox. Results remain
available across repeated polls until the next command, and an active or
uncertain calibration prevents release. Local socket tests use a simulated
session. Native `EyeCalibration_Initial`, `EyeCalibration_Release`,
`EyeCalibration_SendCommand` and `EyeCalibration_GetLastCommandError` now use
this bridge. The native poll consumes a result; the project's separate
internal polling operation retains it. A lost response after consumption is
therefore ambiguous. A successful device stop without an explicit restore plan
returns unknown error 319; local rejections,
transport failures and unavailable mappings also use the unknown fallback.
The handle and result semantics are experimental and differ from Windows,
including stricter single-command ownership and release rules. All tests use a
simulated session; these exports do not establish device compatibility.

The service reserves each calibration handle in `calibration-handles.sqlite3`
in its runtime directory before returning it through the socket or hosted SDK.
A replacement service using that directory continues from the last committed
handle. A delayed command using an earlier handle returns 1025 while a new
handle is active. The database stores a counter only. Removing the runtime
directory starts a new counter at a randomized positive value.

The original calibration worker passes the return value of the Tobii Stream
Engine API into its result record. `GetResult` then converts that value through
the camera DLL switch at `0x180002120`, before the SDK reports it. The switch
is reproduced in `calibration_status.py` and checked against 35 original-code
executions in `evidence/calibration-status-mapping.json`. The stream-engine
return value must not be confused with the device's raw response status. For
the concrete USB start, stop, 2D/3D collect and discard, clear, compute-and-apply and lens
configuration handlers, the platform service's
wire, parser and transaction mappings and handler-specific special case are
source-checked. Wire status `0x20000508` becomes parser error 17 and then
transaction status 9. Collection and discard return Stream Engine error 9.
Wire status `0x20000500` becomes parser error 9 and transaction status 2.
The mailbox preserves raw status and also exposes the mapped HTC error for
these device replies. Start and lens map transaction status 9 to Stream Engine
error 8; stop, collect, discard, clear and compute map it to 9. A successful stop reply
is deliberately left unmapped without a restore plan: the original continues
into profile lookup and may perform another operation before returning, so the device reply alone does
not establish the final outcome. See `evidence/calibration-response-status.json`.
Transport failures, later stop operations, other commands and local Stream
Engine checks remain to be traced; this does not establish hardware behavior.

The conformance tool now checks 1,035 raw statuses across all nine covered
opcodes. For 2D collection (1030), 2D discard (1080) and 3D discard (1081), it
also executes the original handler's status path, including its special branch
and generic converter, for 3,105 comparisons. Diagnostic basename lookup,
status-text formatting and logging are mocked; preconditions, transaction
execution and hardware are outside that boundary. Workflow updates expose the
source-mapped `htc_error` alongside raw device status. Maintenance exposes it
for the checked lens command, and the console prints known mappings. Unsupported
commands and unresolved successful-stop follow-up retain null rather than an
invented error. Calibration diagnostic reads now require the exact submitted
tracker-state ID/opcode; a later query cannot replace the result being consumed.

Further static inspection identifies the stop follow-up as a local calibration
profile check: after a successful device stop, the original looks up a local
calibration, compares its ID with the previously recorded ID, and can restore
the local calibration. For the concrete USB tracker the virtual target builds
an opcode-1110 apply request. It subsequently clears the service's
calibration-active flag; see `evidence/calibration-stop-followup.json`.
The dispatcher can now execute this stop/apply sequence with an explicitly
supplied `CalibrationRestorePlan`, including device and local IDs and an
identity-matched archive when restoration is needed. It waits for the apply
reply and never retries an ambiguous result.
The stop restore's received opcode-1110 status is translated using the USB
restore method and stop handler's own mapping, rather than assuming another
command's behavior. Static call and branch anchors plus isolated source status
conversions cover 1,067 synthetic device statuses; see
`evidence/calibration-restore-status.json`. The transaction-4 branch is
unreachable from this device-response converter but may arise from other local
paths. Preflight, transport failure and headset behavior are not established by
this comparison.
The original device notification
with opcode 3220 updates the current device profile ID. The session now
consumes this event and exposes its last observed ID;
`CalibrationRestorePlan.from_session` can snapshot it when an application
also supplies the local ID and archive. Parsing and conversion matched 103
values against original instructions; see `evidence/calibration-profile-event.json`.
The `WindowsCalibrationProfile` importer reads a user-selected
`calibration.setpm`: two bounded little-endian length-prefixed sections, with
the profile ID preceding the opaque device blob in the second section. Its
payload extraction matched 103 cases against the original instructions; the
outer file framing is statically checked. See
`evidence/windows-calibration-profile.json`. The file's device identity is
not established by this format, so the caller must supply the correct source
serial; serial matching cannot prove firmware compatibility. Event delivery,
the import as a whole and hardware behavior remain unverified.
The launcher accepts an explicit `--calibration-restore-file` together with
`--calibration-restore-serial` and `--calibration-api`. After a successful
stop it compares the selected local ID with the most recent device ID and
applies the selected profile only when they differ and the local ID is nonzero.
A missing device ID or serial mismatch prevents applying the explicit profile. This path is tested with a simulated session only.

The original also continues to the successful stop path if its local-profile
lookup returns an error. The source branch and successful return are checked
in `evidence/calibration-stop-followup.json`. The opt-in launcher option
`--calibration-no-local-profile`, used with `--calibration-api`, selects the
corresponding Linux policy: a successful stop completes without a profile
restore. This is an explicit caller choice, not automatic discovery or proof
that a Windows profile does not exist. It cannot be combined with a restore
file. The standard API looks up a Linux profile by tracker serial at stop; the
lower-level dispatcher reports unknown when no lookup policy has been installed. Simulated
socket and state-machine tests cover the path; device behavior is unverified.

The normal per-user stop policy also follows the original lookup-error branch:
an unreadable, corrupt, checksum-invalid or wrong-tracker local archive is
unavailable for that stop, so a successful device stop completes with HTC status
zero and a diagnostic explanation. It does not apply or replace the archive.
This tolerance is limited to the local file lookup after Stop. A missing device
profile ID, rejected restore, failed background retrieval or failed profile save
still reports its own failure. Explicit archive validation and startup restoration
remain strict. The synthetic stop regressions verify the successful result and
handle release without device access.

The local handle bridge distinguishes an uninitialized worker (`-2`) from an
invalid handle while a worker exists (`1025`), matching those observed device
layer error paths. Other handle-lifecycle differences remain.

The original service converts device events 1040 and 1050 into calibration
active and inactive notifications, respectively. The session records the last
observed value and a notification sequence counter without using either as a
command acknowledgment. Original parser/conversion instructions were executed
and the service's flag assignments checked; see
`evidence/calibration-state-events.json`. Notification delivery, ordering and
freshness are unverified, so these observations do not automatically reconcile
an uncertain or pending calibration command.

The tracker can report a gaze output frequency change via opcode 1640. The
session decodes the signed Q16 value and exposes the last notification as
`notified_output_frequency` in diagnostics. Unsolicited changes are independent
of explicit frequency query and set acknowledgments. The original parser and
callback conversion were exercised on seven inputs, including fractional
values and both signed limits. This is a device-reported setting; actual
sample delivery rate must be measured separately. Opcode 1680 reaches the same
callback through a second format. Its descriptor 0x22af8 carries two typed
unsigned 32-bit words. The original service passes the second as a binary32
float. Six additional comparisons cover different first words and unsigned
values above the signed range. The first word's meaning remains unassigned.

The session also records the source `power_save_active` notifications (device
opcodes 3020 and 3030) and `device_paused` notification (3110, a boolean
payload). Both remain unknown until observed and are reset on close.
For a well-formed 3110 message with a value outside 0 or 1, the original
conversion returns error 1 before invoking its callback. Its caller logs the
error and requests the next message. Linux therefore keeps the last observed
pause state, increments `rejected_pause_notifications`, and continues tracking.
Malformed payload encoding is a separate protocol error. The
parser and conversion were checked against original instructions; callback
registration and state writes were statically traced to the named properties
in `evidence/tracking-state-events.json`. These values are observations, not
yet a replacement for SRanipal module status or proof of user presence.

Static tracing found an additional, potentially useful recovery path. The
original `get_calibration_active_state` calls a tracker virtual method; for the
USB tracker, the constructor installs the vtable at `0x6dad94`, whose slot
`+0x14` targets `0x63e2b0`. That method issues a request through the original
builder at `0x40f8f0`, opcode 1490, and waits for a transaction response. It
checks response status and parses a list of tracker-state fields; field index 8
sets the calibration-active value and its presence flag. The original property
getter rejects an absent flag. This is static evidence of the request path, not
proof of response ordering or physical-state freshness. REA function evidence:
`ev_7d3c820c493b5b6c912aba03b4a1cc5fd3f0a4bbc71ab5e586f04fa3f9a4a0bf`.

`tracker_state_query` builds the empty opcode-1490 request independently. One
hundred request IDs matched the original builder's instructions byte for byte;
see `evidence/calibration-state-query-builders.json`. Device support, ordering
against prior writes, and freshness after reconnect remain unverified. No
device I/O was performed.

The original schema lookup for opcode 1490 selects type 21. Its response parser
reads repeated fields using descriptor `0x22710`, a typed uint32 field ID and
a type-20 length-prefixed string. The independent offline decoder in
`tracker_state.py` extracts the optional calibration field 8, accepting only
`true` or `false`. It rejects inconsistent
lengths, oversized strings and embedded NULs instead of reproducing all the
original parser's permissive behavior. Two hundred synthetic individual fields
matched the original field-reader instructions; see
`evidence/tracker-state-fields.json`. This verifies the field reader for those
cases. In addition, 100 multi-field synthetic payloads containing 460 fields
matched the original response parser at `0x415a00`. This does not verify the
entire transaction, hardware behavior, or state freshness. Missing field 8
remains unknown, never an inactive result.

The decoder now accepts repeated state fields in source order. The updated
comparison covers repeated fields in 100 packets and reproduces the first 40 bytes
of the original state conversion at `0x63e42d..0x63e5ba`, including repeated
assignments and preservation of missing value/presence slots. Those slots
correspond to field IDs 0, 1, 2, 3 and 8. `tracker_boolean_record` exposes the recovered stores,
and diagnostics lists each ID with its observed boolean or null when absent.
Invalid boolean strings are reported as a separate diagnostic error. Neither
this record nor its diagnostics establish response freshness or authorize
calibration reconciliation. Numeric field 7 and other field meanings remain
outside this conversion. See `evidence/tracker-state-fields.json`.

Numeric field 7 is now covered separately by `tracker_runtime_record`, which
produces the full 48-byte value/presence record. The original calls its CRT
unsigned-long parser with base zero: octal/hex prefixes, leading sign,
partial numeric strings, and UINT32_MAX overflow behavior are retained. The
original numeric instructions matched 520 ASCII cases with C-locale whitespace
and locale/errno storage modeled; see `evidence/tracker-numeric-conformance.json`.
The full source state-conversion loop also matched 100 records with repeated
boolean and numeric fields. Diagnostics exposes field 7 by its numeric ID;
its semantic meaning and hardware freshness remain unverified.

The original named getters now establish field 1 as power-save active, field 3
as device paused, and field 8 as calibration active. The functions containing
the corresponding logging strings at `0x623bf0`, `0x6296f0`, and `0x62bbc0`
read value/presence pairs at record offsets 0, 16, and 32 respectively. Their
presence and equality-to-one checks matched 300 isolated comparisons; see
`evidence/tracker-state-getters-conformance.json`. The tracker-method call was
modeled; missing-field error/logging paths and real device freshness were not
executed. Diagnostics exposes these as `queried_tracker_state` and retains
unsolicited notification observations separately. Neither source supersedes
the other or automatically reconciles calibration.

`EyeSession.query_tracker_state()` now submits the query explicitly on the
session's owner thread. The response is correlated through the existing broker
and returned as `tracker_state_result`; a timeout or rejected/malformed
response is reported in `tracker_state_error`. A pending query excludes
calibration commands and graceful stop. It does not alter the observed
notification value or reconcile uncertain calibration. This integration was
tested with simulated replies only and is not an automatic device query.

The private calibration socket also exposes this operation through
`CalibrationClient.query_tracker_state(handle)` and the interactive
`query-state` command. It runs on the service thread through the same mailbox
as calibration writes. Polling `status` returns `state_active`,
`state_inactive`, or `state_unknown`; these are diagnostic observations and
do not resolve an uncertain calibration. A query error is reported as a
rejected or uncertain result. The handle and result slot are shared with the
native calibration bridge, so clients must coordinate access. The socket
round-trip has only been exercised with simulated responses.
The local protocol uses `0xffffffff` as the absent raw-status sentinel for
non-acknowledged outcomes; for an acknowledged outcome it represents the
actual uint32 device status, including the all-ones value. A simulated
end-to-end recovery test covers a timed-out write, a late original response,
the subsequent state query and explicitly attested reconciliation. The late
response cannot complete the query, and the observation does not reconcile
the session automatically. This does not prove query freshness on hardware.
`CalibrationClient.followup(handle)` reads the optional raw restore reply in
a separate non-consuming diagnostic request; `status` displays it. Every
uint32 value is representable. Its request ID must be compared with the main
result because another client can replace a result between the two reads. This
extension is project-private and does not change the Windows SDK ABI.

`CalibrationSequence` provides a presenter-facing controller over the private
client: callers supply validated, distinct HTC-coordinate targets and a
renderer, explicitly confirm each visible target, then separately initiate
compute and stop. It waits for each mailbox result and halts on rejection or
uncertainty without retrying. The socket assigns each accepted command a
process-local request ID and returns it with the result, so the controller
detects results replaced by another client. The handle and result slot should
still be exclusively owned by the controller: another client can consume a
result or initiate an operation. Its tests include simulated local socket
exchanges and result replacement. It is not itself an HMD
renderer, does not verify target geometry or calibration accuracy, and cannot
replace the Windows calibration application yet.
At an idle prompt, `cancel` explicitly submits one stop request and waits for
its result. It does not roll back earlier clear, collection, or compute
operations. If the stop follow-up cannot be established, the outcome remains
uncertain and the handle requires inspection. Input interruption or other text
does not automatically issue a stop command.

An experimental `OpenVRCalibrationPresenter` can provide that renderer by
placing an overlay relative to the HMD or at an absolute seated/standing
tracking-space position. The optional
`sranipal-linux-calibrate-vr` client combines it with the sequence controller
and supports both terminal-confirmed collection and automatic advancement of
the animated five-target profile. Custom targets use a caller-supplied 3x4 coordinate map.
With `--target-profile windows-five` and an explicit `--frame`, the presenter
can use the five original binary32 positions with an axis conversion of
(x, y, -z). This assumes coincident origins. A supplied `--map` overrides
that conversion. The caller
must independently validate the coordinate system and geometry before using it
for real calibration. The presenter owns its OpenVR connection, so it must not
share a process with an independent OpenVR initialization/shutdown owner.
Tests use a fake OpenVR function table and a simulated calibration client; no
SteamVR session, headset rendering, device writes or calibration quality were
tested. This is not yet a replacement for the original calibration application.
Before reserving a calibration handle, the presenter checks every target in both
the device and overlay coordinate systems, validates the timeout, and reads
the selected IPD if lens configuration is enabled. Targets that collapse to
one point at device or overlay precision fail before any lens, start or clear
command. These checks do not establish visibility through the physical optics.

The VR presenter leaves a caller-supplied `--handle` with its owner.
With `--new-handle`, it reports the allocated number and releases it after
successful calibration, confirmed cancellation, or a rejected lens setup
or Start. If Stop returns the tracker's “already inactive” state error,
the presenter asks the service to release its own handle against that exact
Stop request. The service checks that the result still exists and that the
tracker confirmed it was idle. A new dashboard calibration can then start.
The failed final Stop still returns SDK error 1026 and leaves calibration
history unchanged. After a lost or uncertain device reply the handle
remains available for inspection. Simulated SDK and tracker trial

The original Unity calibration coroutine uses the same five-element static
array for its target animation and `CollectPoint`, after issuing a clear
command. The original initializer and both array uses are checked against the
source-hashed CIL in `evidence/calibration-targets.json`; REA managed evidence
`ev_6ada73431ec206c9086a99546b70a03090748b4879dcfff06d8f72d9785dec60`.
The Windows five-target presenter reads the HMD IPD over its existing OpenVR
connection and sends SDK command 7 before starting calibration. It prints the
selected lens spacing and its source. An unavailable system interface or a
property error selects the reference 63 mm fallback. Start waits for the
matching successful lens acknowledgment. Use `--no-set-ipd` to preserve the
current lens setting, or `--set-ipd` to enable this step for custom targets.

The terminal-guided Windows five-target profile prompts for a clear before it displays the first
target. Confirming the prompt clears the active device dataset, and collection
waits for acknowledgment. Use `--no-clear-before-collect` to retain existing
points. Custom target lists require `--clear-before-collect` to select this step.
When the device explicitly rejects a clear, collection or compute request, the terminal-guided
presenter displays the raw and SDK status and offers to stop the active calibration.
For a rejected collection, typing `retry` shows the same target again.
Pressing Enter after regaining fixation issues a new collection request on
the existing handle. Earlier accepted targets remain in the dataset. A
timeout or mismatched reply does not enable this option.

The array evidence does not establish Unity scene
parent transforms or its relationship to the OpenVR headset origin.
Static inspection of the supplied `level0` scene shows that the calibration
camera, its rig, and their root all have identity local transforms initially.
The scene's animator references a `FocusPoint` prefab whose stored transform
has no parent and a scale of approximately 0.05 on each axis. Its mesh
filter references the built-in Sphere submesh with half-extents of 0.5.
The Windows target profile uses the resulting 0.05 m base diameter as the
nominal overlay width. Animated scaling and the sphere shader affect the
original appearance
(`evidence/calibration-scene-hierarchy.json`). REA evidence
`ev_7865e6c4afdf2c405de76e92b3c33e7ef3a082a06b8509c412579400151d534f`
also shows the animation assigns the target's local position and instantiates
the referenced object with the one-argument Unity `Instantiate` overload.
These facts are consistent with root-level placement, but do not establish
Unity clone behavior or the runtime XR pose/origin. The VR
client's `--frame headset|seated|standing` selects a coordinate frame explicitly;
fixed overlays currently retain a fixed orientation and do not automatically
face a moving headset. None of the choices establishes parity without runtime
and physical validation.
# Callback registration capacity

## Explicit device-property and tracker-state queries

The launcher now offers `--device-control-api`, a same-user local socket for
explicit property operations. The installed `sranipal-linux-device` client
supports `query output_frequency`, `query output_frequencies`, `query enabled_eye`,
`query tracker_state`, `query tracker_properties`, `query advanced_output_frequency`,
`query advanced_output_frequencies`, `set advanced_output_frequency HZ`,
`set output_frequency VALUE`, `set enabled_eye ENUM`, and `result REQUEST_ID`.
A submission returns a local request ID. The service thread submits the device
operation and correlates its later reply; the socket thread never performs USB
I/O. Result reads do not consume the record or repeat the operation. The mailbox
allows one queued/in-flight operation and retains 64 results. Request IDs include
a per-server instance prefix to reject stale IDs after restart.

An advanced frequency query returns `[mode, Hz]`, and enumeration returns those
pairs in device order. The setter accepts whole unsigned Hz. It reads the current
list, selects the first entry with that Hz, and rejects a zero mode or missing
entry. After an empty success acknowledgment it saves the Hz as four little-endian
bytes in the Linux state directory keyed by tracker serial. A successful USB
write and a failed local save are reported separately. The ordinary Q16 output
frequency remains independently accessible.

The hosted service and the explicit device-control service restore a saved rate
after calibration synchronization and before stream subscription. The original
capability check at VA 0x61ae28 requires multiple advanced rates. The setter at
0x639fd0 reads the options again before writing the mode, so changes between
advertisements are respected. A first run with no saved Hz starts streaming
without issuing these requests. The bounded headset test uses that same
unchanged acquisition path regardless of saved preferences.

Python and Rust each matched the original x86 code on 15 serialized requests,
19 decoded replies, 50 mode choices and the exact floating-point bits of 13
frequency notifications. The original also accepted an empty
acknowledgement for the rate write. Python comparison
and Rust comparison.
Device support, actual publication rate and sustained timing still need a
live measurement.

`query tracker_state` uses the original opcode-1490 query and the recovered
48-byte value/presence conversion. Its bounded result exposes the named
power-save, paused and calibration-active getters; absent fields remain null.
Numeric field 7 is exposed by its field number because its meaning is still
unassigned. Repeated fields retain the original last-update behavior. This
query does not acquire a calibration handle, reconcile uncertain calibration,
or replace unsolicited state notifications. A result describes the returned
record, whose physical freshness remains unverified.

This project-private protocol is separate from the Windows API. It is opt-in
and accepts requests while streaming. Queries complete with a value;
updates report acknowledgment separately and still require an explicit readback.
Unknown/lost submission replies must not be blindly replayed. Queued operations
are cancelled on shutdown; in-flight operations become uncertain. Graceful stop
rejects pending mailbox work. Simulated tests cover socket-to-service routing,
startup queuing, correlation/replaced results, timeout and cleanup. Hardware
behavior, Windows-equivalent consumer integration and physical outcomes remain
unverified. Socket waits are bounded, but a submitted device operation may still
be in progress when a client times out; read its result or service diagnostics
before further writes.
Device submission runs outside the mailbox lock: status/result reads and close
remain available while a write is blocked. The reserved in-flight slot still
prevents a second submission. Closing during submission permanently leaves the
local outcome uncertain even if that write subsequently returns.

The original `tracker_usb_ttp_t::enumerate_output_frequencies` invokes builder
`0x40f610` for opcode 1630, then expects response schema 6. It dispatches the
decoded array elements to its enumeration callback. The schema parser uses
type 0x18, a byte length, an element count and packed signed Q16 values. It
stores at most ten values and consumes the remaining entries without exposing
them. `EyeSession.query_device_property('output_frequencies')` now reproduces
that enumeration and retains its tuple in `device_properties` for diagnostics.
One hundred varied requests and arrays, including empty and over-ten lists,
match the original builder, schema lookup and array reader; see
`evidence/device-properties-conformance.json`. The Linux decoder additionally
rejects inconsistent enclosing lengths. Actual supported values, device
acceptance and use during configuration remain unverified.

`EyeSession.set_enabled_eye(value)` now sends the source tracker enum 1, 2 or 3
using opcode 3160 and a type-2 integer. Builder `0x40ef40` matched all request
bytes in 100 comparisons, and the original schema lookup expects an empty
acknowledgment. The original platform wrapper maps its higher-level enum
0/1/2 to tracker enum 1/2/3; this session method takes the tracker enum directly.
Left/right/both labels remain unverified. The update uses the shared explicit
control transaction, clears the previous enabled-eye observation and records
its outcome separately. Acknowledgment requires a subsequent query for actual
readback; timeout, malformed success or disconnect remains uncertain and is
not automatically retried. Hardware support, optical effects, persistence,
notification behavior and ordering remain unverified.

`EyeSession.set_output_frequency(value)` now explicitly submits opcode 1620,
matching builder `0x40f650`. The source rounds its argument to binary32,
multiplies by 65536, and truncates to signed Q16. One hundred positive
representable request values match the original bytes; the original schema
lookup confirms an empty successful response. The Linux setter rejects
nonfinite, nonpositive, out-of-Q16 and quantized-zero values before I/O; this
does not establish the actual device-supported range. No update is automatic.
The query/control broker serializes it against other operations, invalidates
the previous frequency observation, and records pending, acknowledged,
rejected or uncertain outcomes in `device_property_updates`. Acknowledgment
does not populate a measured frequency: callers must explicitly query again.
Timeout, malformed success or disconnect is uncertain and never implicitly
retried. Diagnostics exposes the update result separately. Physical acceptance,
units, effects on subscriptions and readback ordering remain unverified.

The original `tracker_usb_ttp_t::get_output_frequency` calls builder
`0x40f630` for opcode 1610, expects response schema 5, and copies the Q16
float value. `tracker_usb_ttp_t::get_enabled_eye` calls builder `0x40ef20`
for opcode 3170 and expects schema 1. Its numeric mapping at
`0x636454..0x636480` preserves values 1 and 2 and maps other wire values to 3.
Left/right labels are not assigned here. Original builders, schema lookups,
scalar readers and that enum mapping match 200 request/response comparisons;
see `evidence/device-properties-conformance.json`.

`EyeSession.query_device_property('output_frequency')` or `'enabled_eye'`
explicitly submits a request on the owner thread. Session polling correlates
the response into `device_properties`, or reports rejection/timeout through
`device_property_errors`. Diagnostics includes both. Queries are serialized
against calibration commands, state queries, other property queries and stop;
no request or retry happens automatically. Simulated tests cover success and
failure. Physical firmware support, actual frequency units, enum labels and
freshness remain unverified. The enabled-eye getter in the source also checks
protocol >= 65543. The Linux platform service uses the negotiated version for this check.

The original HTC eye-device time-sync method decrements its default limit of
1000 before testing it, permitting 999 process-callback/update pairs. It ignores
the processing return and succeeds only when the update returns zero.
`eye_timesync_retry.reference_timesync_retry` reproduces this control flow with
injected engine operations. It matched 106 isolated original loop comparisons;
see `evidence/eye-timesync-retry-conformance.json`. Actual engine callbacks,
USB clock calls and integration with the Linux service remain unverified.

The Linux legacy clock exchange checks its deadline before both USB transfers.
Expiry before the OUT leaves the eye stream and its previous offset intact.
A later service step can begin a new sample. Expiry after a completed OUT,
before the IN reply, ends the session with a distinct error identifying the
sent request. The service does not replay it. If the kernel reports that the
device disappeared while reading the reply to a fully transferred legacy clock
request, the service can enter its configured identity-bound reconnect path.
The new session obtains its own clock sample. A failed or partial OUT and a
reply timeout remain terminal for this exchange.

A submitted ctrl1 USB read that reaches its kernel timeout counts as a rejected
clock sample. During startup, gaze publication waits for the next accepted
offset. During periodic synchronization the runtime retains the previous
estimate. A missing tracker still follows the disconnect path. This behavior
is covered with simulated USB events; the suitable lifetime of a previous
offset on physical hardware remains unmeasured.

The local time-sync API now optionally retries unanswered clock requests across
service steps, allowing polling between samples. Enable it with
`--time-sync-api --time-sync-attempts N` (1–999, default 1). When a clock read uses the entire step deadline, the service polls the bulk endpoint before trying another clock sample. Queued gaze, image and control replies can therefore advance during a slow SDK synchronization request. Retries end on
a completed exchange, the attempt limit, or client timeout. This uses the recovered HTC
limit but is a Linux scheduling policy, not proof of original engine timing:
the original engine callback and the Linux USB sample are different boundaries.
Native-to-service tests cover success, exhaustion and client expiration; live
clock behavior remains unverified.

The eye getters now check initialization before null output, following the
original enabled-eye paths. The original early returns were compared across
48 flag combinations in two supplied SDKs; see
`evidence/sdk-eye-null-precedence.json`. The original disabled-eye policy and
full initialization behavior are not established by these comparisons.

The supplied SDK's common eye event callback selects the legacy callback
list whenever it contains an entry; it selects the v2 list only if the
legacy list is empty, and skips both when neither list has entries. It does
not deliver the same event to both lists. The Linux polling bridge now uses
the same selection policy, with list selection and snapshot under its own
mutex. `evidence/sdk-callback-selection-conformance.json` records 6,561
original-instruction selector comparisons across list lengths 0–80, and a
synthetic bridge test checks the handoff when the legacy callback unregisters.
This does not validate the original's callback timing, locking, or concurrent
registration semantics; the Linux worker still polls the latest-frame file.

The original SDK's `RegisterEyeDataCallback` scans its callback vector for
duplicates at VA `0x180008a43..0x180008a60` and grows the vector when its
capacity is exhausted at `0x180008a82..0x180008a90`. The v2 registration has
the corresponding scan and growth at `0x180008ce3..0x180008d30`. These are
static instruction observations from SDK SHA-256
`58aaa3ba3e3c3501af79cf80d2c0deed584a7927742beac3a78511b8c328e83e`, not
live execution. The Linux bridge now uses dynamically sized, lock-protected
callback storage rather than its previous 64-callback limit. Offline tests
register and deliver 80 callbacks, unregister one, and verify release clears
the remainder.

For a hosted eye SDK, the first callback in each version registers the shared
camera handler followed by its predictor if enabled. Registration waits for
each module lookup. A rejection returns the runtime status to the caller. If
only the camera succeeded, the client retains that handler and a retry looks
up only the missing predictor. Successful registration can precede the first
subscriber connection or frame. Additional callback addresses use the local
list. Removing the last address from either list retires its camera handler,
including when the other version still contains a callback. The Linux SDK
waits for an already running callback during external retirement and supports
unregistering from inside the callback. On a lost Linux runtime connection,
stale callbacks expire. The Windows lower-level client's callback map can
survive its explicit DestroyContext. Registration comparison.

Hosted camera and predictor outputs wake one socket worker per subscriber.
Each listener has a bounded queue of 16 immutable snapshot references.
Lifecycle and producer transitions discard unsent events from the previous
output lifetime. A reader that falls behind can lose older events. The queue
depth is a Linux scheduling choice. Physical end-to-end latency and Windows
overload behavior still require measurements. Four private Wine trials used a
camera-only v2 initialization and exercised the v1 and v2 public callback
functions separately. Both SDK builds received every ordered sample with the
expected gaze and timestamp. Callback delivery traces.


The Linux master channel now opens a TCP connection to an explicitly supplied
loopback port through runtime_tcp.open_registration. Both original constructors
(RVAs 0x15f0 and 0x1920) pass protocol 48 to the socket initializer. The master
constructor configures a 30,000 ms receive timeout and a 27,600,000 byte receive
limit. The alive constructor sets a 1,000 ms receive timeout. The failure path
at RVA 0x2d50 sends the 14 bytes of "Are you alive?" on the separate channel.
The master implementation uses a caller-selected timeout, defaults to one
second, and makes a single send. Its nanomsg transport ID is independent of
the ViveSR sequence in the application payload. A loopback fixture exercises
the handshake, registration, stale transport reply, valid reply and teardown.
Compatibility with a running vendor runtime remains unverified.

Callers can supply the separate alive port to
`open_registration(master_port, process_id, version, alive_port=alive_port)`.
After a submitted registration exceeds its receive deadline, the client sends
the 14-byte probe on that channel. A correlated reply returns status 1022.
Failure to complete the probe returns 1036 and closes both channels. The
reference branches at client RVAs 0x2dd0 through 0x2e49 use the result of
nn_errno following nn_recv and free the reply without inspecting its payload.
Linux maps a completed probe or a transport failure onto those two branches.
It retires the master TCP stream on timeout because a partial frame can remain
in that stream. After a successful probe, a subsequent explicit registration
opens a fresh master stream with the next ViveSR sequence. The loopback test
covers both outcomes after an incomplete master response. The native export uses the same recovery statuses. Windows peer interoperability remains open.

A successful registration now ends with the original destroy-context exchange
on leaving the Python registration scope. Explicit disconnect returns the signed
peer status. The 14-byte command-2 request uses the next sequence and contains
the process ID and three zero fields. The Linux scope closes both transports
after the exchange. An existing application exception takes precedence over a
cleanup failure and retains the latter as an exception note. Original client
RVA 0x4de0 returns zero for an absent master and clears the master pointer
after consuming the reply. The conformance report in
`evidence/runtime-destroy-conformance.json` covers 36 present/absent calls
using the supplied client with transport and cleanup dependencies mocked.

The Linux server entry point `serve_context_connection` accepts an established
TCP peer and dispatches context commands to a caller-supplied runtime backend.
In the supplied ViveSR_Runtime.dll, the create handler calls ViveSR_CreateContext
with an empty name and option zero at RVA 0x7afe. Destroy calls ViveSR_DestroyContext
at RVA 0x7b87. Both allocate a six-byte response, copy the request sequence
from offset four, store the API's 32-bit status at response offset two, and
invoke the corresponding installed listener with that status. The Linux
handlers implement these operations and accept the version-bearing create
request. A real loopback test connects the Linux client and server, using a
controlled backend to exercise rejection, retry, context reuse and teardown.
The standalone service still needs a production context backend and startup
integration. Listener concurrency and Windows peer interoperability remain open.

The Linux alive-port entry point `serve_alive_connection` handles probes on
a separate accepted socket. In ViveSR_Runtime.dll, the second endpoint
constructor at RVA 0x679a receives the callback object with vtable RVA 0xc980.
The dispatch at RVA 0x3d83 invokes slot 0x10. Its target at RVA 0x9b70 sets
the reply length to one and requests a one-byte allocation. This callback
does not assign the byte a value. The Linux handler sends a deterministic zero.
The client consumes the reply as a liveness signal. An independent loopback
test exercises repeated probes and transport-ID correlation over one connection.

Pass `--runtime-ports 0 0` to the eye-service launcher to open the context
and liveness listeners once the service enters streaming. The launcher prints
the selected loopback ports to stderr. Two explicit distinct port numbers
give clients a stable address. Each accepted master connection owns its
registration. Repeated create reuses it, and destroy, disconnect or shutdown
releases it. A context request while the service is stopping returns -2.
The host closes both listeners and interrupts idle peers during shutdown.
This is a Linux ownership policy. The Windows module command set, native SDK client integration and
reference-peer validation remain open.

With identity-bound eye reconnect enabled, the shared runtime now keeps its
master/alive listeners, discovery-file lock, callbacks and client contexts
while the closed eye producer is replaced. Fresh facial frames remain readable
through the existing context during that gap. Existing started eye handles
resume when the replacement reaches streaming; pending split eye reads are
discarded, including a read interrupted by the replacement itself. Predictor
bypass settings survive until the last corresponding module is destroyed.
If an explicitly allowed wearable fallback changes available modules, existing
predictor handles report unavailable until image processing returns. Normal
shutdown, retry exhaustion, identity rejection and unresolved calibration still
end the host. Calibration handles are retired as described below. The supervisor
retains its numerical pipeline, including the independent legacy history after
bypass modes diverge and both versions' previous outputs. A replacement attaches
to the host before startup so existing settings apply to its first frame. Its
capabilities follow any explicit wearable fallback during startup. USB handles,
image buffers and synchronization samples are recreated. Status dispatch keeps
its numeric scheduler for an unchanged predictor generation, with a new sender
for the reopened HID. An unresolved send remains unresolved across recovery.
See prediction continuity.
Loopback tests with simulated USB
disconnection cover the recovery path; physical unplug/replug and an actual
VRCFaceTracking session still require validation. See
runtime recovery evidence.

The facial-tracker launcher also accepts `--runtime-ports MASTER ALIVE`.
Registration becomes available after the camera runtime opens. On capture
failure with reconnect enabled, the launcher retains its listeners, client
contexts and logical modules while waiting for the same camera. It reattaches
the retained hosted histories when capture recovers. For combined tracking,
run the eye launcher with `--runtime-ports` and the facial launcher with
`--hosted-input` in the same runtime directory. Set
the SDK client's `SRANIPAL_LINUX_MASTER_PORT` to the eye master port. The
facial launcher needs no TCP listening ports for this arrangement; its
`facial-input.sock` supplies events. `./start-tracking` enables this automatically.
Select `--version both` for both continuous facial SDK versions and `--preview`
for their images. Hosted versions use their own postprocessors over the shared
30-value model result. The eye host accepts facial modules backed by fresh,
validated raw inputs and reports unavailable input through facial status.
Starting a facial predictor rechecks raw input availability. If that
producer disappears after module creation, start returns 1023 and the client
can retry the same handle when inputs resume. While the shared listener is
open, a fresh facial producer can serve facial clients independently of the
eye service state. Both families
share one SDK context. Running two independent TCP hosts instead requires
distinct ports. The reconnect integration test exercises both
channels over TCP with a simulated camera.

The compiled library exports `CreateRuntimeConnection()`. With `--runtime-ports`,
the launcher publishes both port numbers in its frame directory. Clients in
that directory prefer the eye host (which can serve both families), then the
facial host. The SDK checks the launcher's file lock before using the ports.
The lock expires on shutdown or process exit. Set `SRANIPAL_LINUX_MASTER_PORT`
to select a specific host explicitly. The call registers the process using the Linux version string,
retains the acknowledged context across calls, and returns the signed peer
status. `SRanipalLinux_DestroyRuntimeConnection()` explicitly sends the global
teardown request and closes the connection; it invalidates other clients' module
handles too. Automatic library unload only closes its local transport and
callback resources. Normal SDK Release should be used to stop a client's
selected modules. The Linux
implementation uses a one-second deadline, returns -3 when it cannot select a master port, and normally connects to an already running host.

For on-demand startup, install the supplied systemd user units or link the
project copies in your user manager:

```sh
systemctl --user link "$PWD/systemd/sranipal-linux-eye.service" "$PWD/systemd/sranipal-linux-lip.service"
systemctl --user daemon-reload
```

The user manager needs the installed Python CLI programs on its PATH. For a
project virtual environment, activate it in the terminal and run
`systemctl --user import-environment PATH`. The client and service must use
the same frame directory. Set `SRANIPAL_LINUX_AUTOSTART=eye` or `lip` in the
SDK application's environment. On a new connection, discovery checks the
selected service’s endpoint record. A running service of the other family can
continue serving its clients during activation. If the selected service is
absent, Initial and CreateRuntimeConnection request it and wait up to ten
seconds for its ready ports. An explicitly configured master port takes
precedence. Subsequent calls can discover a service that took longer to start.
Set `SRANIPAL_LINUX_AUTOSTART=both` for an application requesting eye and
facial tracking. A facial Initial call uses a fresh publication of the
requested SDK version or starts the facial service and waits for one. If
the eye host is already running, the SDK registers facial modules with it.
If the eye host is absent, facial clients read the same SDK frames directly.
An eye Initial call can then start the eye host independently. Each headset
service starts only when its channel is requested.
Systemd owns the running service after the SDK disconnects. Stop it with
`systemctl --user stop sranipal-linux-eye.service` or its lip equivalent.
The supplied eye and facial units each wait up to ten seconds for their USB
device to enumerate. The eye unit maintains the HTC status exchange when a
matching control interface is available. The facial unit configures the verified VIVE Facial Tracker, queries its
packing mode and enables streaming each time it opens the camera. A changed
sensor setting or packing mode after reconnect is covered by the same startup
sequence.

Discovery also selects the alive port. For an explicit master port, set
`SRANIPAL_LINUX_ALIVE_PORT` to the alive port printed by the same launcher. If a submitted master request times out while reading
its reply, the native client opens this separate loopback channel and sends
the original 14-byte probe. A reply with the matching transport ID returns
1022. An unavailable endpoint or uncompleted probe returns 1036. The client
discards the incomplete master connection. An explicit retry of
`CreateRuntimeConnection` opens a new one. A timed-out module operation may
already have taken effect on the host. The SDK does not replay it.

The native `LaunchEyeCalibration(void *callback)` export runs
`sranipal-linux-calibrate-vr`, waits for it to exit, and returns its result.
The SDK searches `PATH` first. When that command is absent, an SDK loaded by
absolute path from an installation's `lib` or `lib64` directory also checks
the same prefix's `bin` directory. A library loaded from this project's
`build/native` directory checks the checkout's `.venv/bin` directory.
A selected Monado OpenXR runtime
uses the native overlay helper. SteamVR and systems without a recognized
active OpenXR manifest use `libopenvr_api.so`. Set
`SRANIPAL_LINUX_CALIBRATION_BACKEND` to `openvr` or `openxr` to override
this selection. Follow the headset height and lens-spacing guides until both
checks complete. The presenter
then opens a new handle, reads the final IPD, starts calibration and clears
the dataset. In the headset, follow the
five animated targets until the last one disappears. An acknowledged collection
advances the display. A successful run computes, stops and releases the handle.
The default SDK path works without a terminal. It needs the running
calibration endpoint and the selected compositor. On Monado the helper needs
`XR_EXTX_overlay` and `XR_MNDX_egl_enable`. SteamVR needs a discoverable
OpenVR library.

To override these settings, set `SRANIPAL_LINUX_CALIBRATION_ARGS` to a JSON
array of presenter arguments. Existing configured profiles retain terminal
confirmation. Include `--automatic` with `--target-profile windows-five`
to use timed collection in a configured profile or a direct command-line run.
Select `--fit-guide` to include fitting in such a profile. The guide uses
fresh local Eye v1 publications in headset space. Opening the SteamVR dashboard
during fitting cancels the SDK launch with status 2002 before any calibration
command. `--fit-timeout SECONDS` optionally bounds the guide. The default
waits for the wearer to finish the adjustments or cancel.
The hosted eye service opens the same-user calibration socket when it reaches
streaming, before it advertises the SDK ports. The presenter inherits the
runtime directory from its parent and uses this socket to reach the same
calibration dispatcher as the native SDK. Standalone launches use
`--calibration-api` to enable the socket. A custom presenter executable may be supplied in
`SRANIPAL_LINUX_CALIBRATION_PROGRAM`. The SDK starts that executable directly
with no arguments. Linux uses a per-user file lock for competing SDK launches.
Directly launched third-party presenters do not acquire that lock.

In the MSI SDK the disabled flag returns 1034, the process-exists branch
returns 2001, and the configuration lookup failure returns 1031. Linux uses
`SRANIPAL_LINUX_EYE_ENABLED=0` for the disabled branch and maps configuration
or spawn failures to 1031. The Windows finish coroutine passes the signed
result from `GetResultErrorCode` to Unity's `Application.Quit`. The Linux SDK
and its bundled child share an anonymous result descriptor for this launch.
After the child exits normally the SDK reads its full signed status and
checks the low byte against the process exit status. An incomplete or mismatched
result makes an otherwise successful bundled launch fail. A custom executable
uses the ordinary process exit status. The integration
test drives accepted calibration and rejected compute replies through the
service and verifies that the native caller sees 0, 1026 and −2. After a
collection failure the presenter returns the final target's SDK status. An unresolved command
returns a generic failure locally. Hardware error handling and gaze accuracy
still require comparison with the headset.

Setting `SRANIPAL_LINUX_EYE_ENABLED=0` now applies the observed disabled-eye
return paths to both public eye-data getters, parameter reads and writes,
calibration-needed status, calibration handle initialization/release, command
submission and calibration launch. These calls return 1034 before checking
the output or contacting a service. The last-command poll returns true and
preserves the caller's error word. The original image getter follows its
existing initialization checks. The Linux environment setting is evaluated
on each call. Windows obtains the flag from its settings provider and caches
it. The comparison tool covers both SDK builds in 64 isolated calls.

When a host is discovered or explicitly selected, the native `Initial` entry point
establishes or reuses the host context before module dispatch. A context error
reaches the caller before frame availability or the legacy eye enable check.
This follows the ordering of SDK RVAs 0x72d4 through 0x7304. The legacy eye
branch tests its enable setting at 0x7348. The v2 branch at 0x75c0 enters
camera module discovery directly. With no discovered host and no explicit master port,
the standalone transport gates eye and lip initialization on fresh published frames. The original's module discovery,
creation, startup, licensing and release sequence requires further integration.

With an IPC host selected, native GetStatus now recognizes the SDK readiness
flag immediately after a successful CreateRuntimeConnection. A null status
pointer then returns 1004. Releasing the last initialized module clears the
SDK flag while preserving the client connection, matching the flag update at
MSI SDK RVA 0x7b59. A subsequent explicit CreateRuntimeConnection registers
again. Initial can reuse the retained client connection. The native loopback
test exercises a rejected re-registration and subsequent success. For valid
module selectors, the current Linux public status still derives from local
initialization and frame freshness. Windows queries ViveSR module information
at RVA 0x7c15. Full module-information RPC remains open.

The Python context client and server now exchange module-information command
21. ViveSR_Client RVA 0x655b narrows the module ID to 16 bits and sends a
34-byte request at RVA 0x65b2. Linux zeroes its trailing 20 bytes.
ViveSR_Runtime RVA 0x86e1 sign-extends the module ID, calls the module backend
and returns a 26-byte reply containing sequence, status and the entire 20-byte
record. The SDK interprets its signed state at record offset four. The Linux
server passes through backend records, including on errors. Its current
production host has no module-ID registry yet and reports 1011 for an unknown
module after registration or -2 before registration. Error records are zeroed.
Native GetStatus still uses the frame path pending module creation and ID
assignment. A loopback test exercises ID narrowing, returned status and
preservation of opaque record bytes.

Module creation now runs over command 10. Client RVA 0x50dc takes the low
16 bits of the requested type, and the server at RVA 0x7d12 interprets them
as signed. The reply contains the sequence followed by signed 32-bit status
and module ID. The original initializes its output ID to INT32_MIN before
calling the backend. Linux exposes both returned values to the Python caller.
The eye host accepts types 11, 12 and 14; the face host accepts 9, 10 and 15,
from the corresponding SDK initialization branches. Module IDs are global by
type, beginning at zero. Destroy leaves an unused slot; only global context
teardown resets allocation. Context creation is idempotent. New modules start
in raw state 0; Initialize sets 1, Start sets 2, Stop sets 3, and Release sets 4.
The original transition restrictions and PID owner-set behavior are recorded
in global lifecycle evidence.
A repeated Start from the same PID does not add another reference. Stop removes
that PID and keeps the module running if other owners remain. Owner-zero Stop
forces the stopped state without clearing other owner keys.

After CreateRuntimeConnection, native clients can use
`SRanipalLinux_CreateModule`, `SRanipalLinux_ModuleCommand` (11 through 15),
and `SRanipalLinux_GetModuleInfo`. The information buffer holds 20 bytes. Each
exchange validates reply correlation before copying outputs. Explicit wire
DestroyContext resets the global registry; a socket EOF only detaches that
connection. Automatic process-death reclamation is not yet established by
reference evidence, so the host does not invent a PID-removal policy.

Command 16 carries source, destination and mode in three signed 16-bit fields.
Modes 0 and 1 attach identically in the supplied API; -1 detaches. Invalid modes
return 1013, and a state-0 endpoint returns 1014. Destroy removes incident links.
The Linux host supports the four camera-to-predictor pairs used by the SDK.
Generic plugin graph scheduling outside those pairs remains unimplemented.

Hosted standard Initial supports eye v1 (11,12), eye v2 (11,14), lip v1 (9,10)
and lip v2 (9,15). Repeated Initial reissues Create, Initialize, Start and Link;
it does not merely return an existing initialized flag. Confirmed failure
attempts Stop, Release and Destroy for the camera and selected predictor,
short-circuiting cleanup only for the failing handle. It follows the original
stored-handle changes while preserving earlier successful initialization flags.
Consequently, a failed initialization can invalidate a shared camera used by
another SDK version. This behavior is reference compatibility, not rollback
isolation. Transport failure still invalidates the local connection.

SDK Release sends Stop for the shared camera and selected predictor, ignores
confirmed Stop errors, retains stored IDs, and clears the selected initialization
flag. It does not release or destroy the modules. GetStatus uses the original
shared camera selector for eyes and the stored legacy predictor selector for
lips, including the original cross-version quirks. The controlled original
SDK lifecycle comparisons
include repeat calls, failures and cleanup errors.

The Linux module can request a facial snapshot from the combined host over
its existing loopback SDK connection. The request names the camera and Lip v2
predictor that the registered process owns. The reply contains the frame
sequence, timestamp, 60 weights and optional preview from one publication.
The host checks the active camera-to-predictor link and raw-source freshness.
When the continuous producer's output and the hosted prediction correspond
to the same capture, the bridge can keep the continuous prediction history.
A producer that supplies only raw inputs uses the registered predictor's
weights and preview. The consumer can work with just the endpoint visible in
its frame directory. The combined host clears pending camera inputs and old
predictions when the source reconnects and preserves each numerical filter's
history. Combined host trial

Hosted standard GetEyeData/GetEyeData_v2/GetEyeDataAndImage retrieve camera
field 3 first, then metadata or predictor fields. Lip getters retrieve predictor
metadata, weights and optional preview in one request. A stopped shared camera
therefore rejects eye polling and native callbacks even when the independent
Linux producer continues publishing. Consecutive camera/predictor reads reject
intervening producer or lifecycle changes instead of mixing samples. Successful
reply field IDs and sizes are validated before copying; predictor errors retain
the first successful camera write without reproducing the original SDK's
uninitialized stack output. The explicit Linux frame/capability APIs remain
separate interfaces to the continuous producer. See the
getter contract.

Hosted eye initialization now queries camera module Boolean property 14
before creating the prediction module. In EyeCameraModule RVA 0x4065 the
getter requires both the pointer at private offset 8 and a nonzero flag at
offset 0. The getter returns success and writes a single Boolean byte.
The original predicate matches all 512 flag/pointer test cases in
`evidence/eye-camera-available.json`. The Linux host derives the value from
the selected eye service's streaming state. This is a host approximation of
the Windows private state. Command 19 carries the module ID and parameter
number with a one-byte output slot. Like the original SDK, hosted Initial
uses the returned byte even when the peer reports a query error. A false byte
returns SDK status 1038 and aborts startup before
prediction creation. Physical readiness and the original configuration
provider still require validation.

With a ViveSR client connection, `IsUserNeedCalibration` requests Boolean
property 13 of the stored eye camera. The rebuilt host reads the measurement
mailbox, so a query can succeed before an expression image arrives. A missing
device interface returns 1023. A missing required measurement can return 13.
Both carry a false value in the Linux host's reply.

The original SDKs forward `GetEyeParameter`, `SetEyeParameter` and
`IsUserNeedCalibration` whenever their client connection exists and eye
tracking is enabled. This includes the default camera ID of zero before
initialization and the retained ID after release. For getters, a complete
response copies the Boolean byte or eight-byte sensitivity even when the
module reports an error. Callers must inspect the status before using that
value. Without a client connection or standalone eye initialization, the
rebuilt SDK returns −2 and leaves the output untouched. The hosted setter
forwards the supplied double to camera property 2, which decides whether to
accept it. The original SDK and client pairs passed 90 isolated cases covering
camera IDs, enable state, output bytes and returned status. Windows property replay

ViveSR_Client uses command 19 to read property 2 and command 20 to write it,
with type 3 and an eight-byte value slot. The host reads or updates its independently
owned camera filter. A fresh host uses the camera defaults (sensitivity 0.007,
output smoothing initially disabled). Hosted settings do not change the
continuous stream's filter. Standalone clients can control that separate filter
through the Unix socket enabled with --enable-parameter-api. The filter uses Linux monotonic time truncated
to whole milliseconds, matching the tick resolution in the reference routine.
The Windows and Linux clocks have not been compared during live capture. Loopback tests
exercise these calls through the compiled SDK using a synthetic session.

With a runtime connection, both public clock calls use the stored eye camera
handle even before `Initial` and after `Release`.
`SRanipal_GetSystemTime` requests structure property 16, sign-extends each
32-bit reply word, shifts the high word left by 20 and combines them with
bitwise OR. A complete reply updates both the timestamp and the module status,
including on errors. Normal camera replies contain two 20-bit words. Linux
preserves the caller's timestamp if a connected host sends an incomplete reply.
The binary comparison covers both
Windows SDK and client pairs. In a separate loopback trial, both original
Windows SDKs and the Linux SDK returned 1011 and zero before eye initialization
on the standalone Rust host. All three read the host's monotonic clock after
initialization and again after release with the synthetic producer available.

Hosted SRanipal_UpdateTimeSync uses command 20, camera property 15, boolean
type 0 and one payload byte set to 1, matching the SDK and ViveSR_Client
setters at RVAs 0x8ed0 and 0x6430. The hosted SDK and optional Unix socket
submit requests to the same service thread. A completed clock exchange returns success even when its round trip exceeds
6 ms, matching the engine branch at RVA 0x15b66a. The estimator discards
that sample and keeps its previous offset; gaze waits if there is no prior
offset. A ctrl1 timeout supplies no reply and can use a remaining retry.
Diagnostics expose the last completed reply’s round trip separately from the
selected offset sample’s round trip. Exhausting the configured attempts with
no completed exchange returns −1. EyeCameraDevice.dll returns the loop result
at RVA 0xa53a, and EyeCameraModule.dll forwards it at RVA 0x40fe. An
overlapping request, expired client wait, deadline before USB submission or
shutdown returns DATA_NOT_FOUND (13). Both original Windows SDK builds observed
−1 after three unanswered simulated attempts and 0 on the next request after
a retry succeeded. Direct ViveSR clients can also use the zero Boolean value:
the original device routine stores the argument but enters the same retry loop.
Both transports support --time-sync-attempts within
the Linux request deadline of 400 ms. Hosted launches default to the
reference limit of 999 attempts. Standalone launches default to one attempt. The physical transfer, timing and
Windows device-side return codes remain unverified on the headset.

An initialized hosted eye SDK now uses the camera structure properties for
all four EyeCalibration exports. SRanipal.dll RVAs 0x9140 through 0x92ef
select property 4 to acquire a handle, 5 to release it, 6 to consume the
command result, and 7 through 12 for calibration operations. IPD and point
commands carry a handle and three binary32 floats. Other setters carry a
four-byte handle. ViveSR_Client tags these messages as structure type 4.

The Unix calibration client and standalone native SDK attach a random 64-bit
token to handle initialization in two previously unused request fields.
If the initialization reply is lost, they issue one read-only lookup for that
token. Only the handle from that allocation can be returned. Release and
disconnect invalidate the lookup. An older server can still allocate a
handle normally, but cannot recover a lost initialization reply. The original
ViveSR structure-property transport retains its Windows wire format.

The hosted and Unix interfaces share the service's calibration handle,
dispatcher, and result. Normal hosted startup enables this control once
streaming. With identity-bound reconnect, a USB or HID disconnect retires the
old control and its handles. A matching start rejection leaves an idle session
eligible for reconnect. An acknowledged lens-setting command also preserves
the prior calibration state. For a completed operator reconciliation the
control remembers the attested active or inactive state, even if disconnect
has already cleared the session object or the client consumed the result.
Confirmed active calibration and a lost start reply both suspend automatic
reconnect. A successful
HTC stop result, including any selected profile follow-up, permits reconnect
even if the client has not polled the result. On disconnect the dispatcher cancels any request
still in its queue. That request preserves the previous calibration state and
is never replayed on reconnect. If a pending calibration request disappears or a different transaction replaces it,
the dispatcher returns an uncertain result. A matching device rejection retains
its raw and mapped error codes. If a profile restore loses its reply after an
acknowledged stop, the raw stop status remains zero and the overall result remains
uncertain. A command already handed to the device writer
has an uncertain outcome until its completion is known. With unresolved calibration the launcher ends the run.
Otherwise a new session can start on the selected tracker. Handles
are unique across those sessions within the running service process. An explicit
restore file is loaded once for the run, bound to the selected unit serial.
Reopening the tracker installs the same stop policy. Applying the profile
still requires the calibration stop workflow. Console calibration requires a
single session. The Linux
SDK keeps its standalone Unix path for callers without an initialized hosted
eye module. A compiled SDK test uses loopback with the Unix endpoint closed
to exercise start, point collection, result consumption, stop and release.
Simulated replies verify error reporting. Target presentation, device
accuracy and persistent calibration still require hardware comparison.

The windows-five presenter follows the three SRanipal_CalibrationAnimator
coroutines in the calibration Assembly-CSharp.dll. The first point appears
after two seconds and grows for one second with the original overshoot curve.
Subsequent points wait half a second, then change position and width over half
a second using quadratic easing. Each arrival holds for half a second before
collection in automatic mode, or waits for operator confirmation in manual mode.
After an acknowledged collection the target waits
0.2 seconds and shrinks for 0.2 seconds. The presenter uses monotonic time
and samples the curves at up to 90 Hz. Actual Unity frame timing and the
headset compositor's scheduling have not been compared.

On OpenXR the presenter submits the held target on another renderable frame
immediately before it sends Collect. A slow or stalled helper can stay alive
through the hold. If the runtime rejects that frame, automatic calibration
stops the active session before sending the point. The fixation measurement
also checks a submitted target at the beginning and end of its sample window.

The compiled SDK ran fitting, all five targets, compute, stop and profile
retrieval against the native tracker on simulated USB. A clocked test matched
each USB point to the binocular quad held at the Windows target position and
focus diameter for the half-second dwell. On an isolated Monado compositor,
framebuffer inspection placed all five targets in both eyes while HelloXR
retained its foreground session. Physical eye relief, perceived focus and
post-calibration accuracy still require a headset trial.
[SDK and USB tests](../tests/test_openxr_usb_calibration.py) ·
Monado framebuffer and SDK evidence

Run `tools/verify_monado_overlay.sh --sdk` from the checkout to repeat the
framebuffer and SDK checks with an isolated simulated HMD. The verifier
accepts the Monado installation prefix and the path to Khronos `hello_xr`
as optional positional arguments. It uses a private X server and software
rendering, so the foreground app inside the test is HelloXR.

In the Windows calibration coroutine, collection follows the intro-animation
wait. Each completed collection contributes to a failure flag before the outro
and next target. If any collection failed, the coroutine skips compute and
jumps to handle release. The automatic Linux presenter follows the same target
order and suppresses compute after an acknowledged collection failure. It
issues an explicit stop before releasing its own handle because the Linux
service tracks active calibration independently of the presenter. The
coroutine tracks visual success separately from its final SDK result. If an
early target failed but the final target succeeded, it displays failure, skips
compute and returns SDK code zero. The Linux SDK matches this behavior and
keeps the prior successful calibration date. During a dashboard launch, the
bundled presenter also sends the finish flag through a per-launch local socket.
A confirmed failure returns the dashboard to its landing page and releases the
eye framework. Success opens the gaze evaluation page. Custom presenters that
supply only an exit code continue to use that code for the page transition.
Dashboard finish callbacks

During the automatic profile, opening SteamVR's dashboard cancels with SDK
status 2002. An idle, active sequence stops once. If a collection is in flight,
the client waits for that request's matching reply before asking the tracker
to stop. It can repeat a non-consuming socket read after a transient transport
error. An expired or mismatched response leaves the handle available for
inspection. The last successful calibration timestamp records acknowledged
compute and stop independently of the optional archive export.

The fitting canvas disappears during the ready transition. During processor
startup a separate overlay shows “Look at the dot.” for two seconds, concurrent
with the first target animation. A confirmed terminal outcome displays
“Calibration Successful!” or “Calibration Failed!” for three seconds. Opening
the dashboard bypasses the finish display. The two result textures use original
scene text and geometry with independently drawn Linux artwork.
Windows coroutine comparison
Scene comparison
See `evidence/calibration-targets.json` for the original method and instruction
offsets. In the Windows height guide, both pupil-position flags must be set
and the mean pupil Y must be strictly between 0.35 and 0.65. The IPD guide
checks both origin flags, reads the pupil X coordinates and the OpenVR lens
spacing, and uses the 62–69 mm clamp and 0.06 tolerance from the coroutine.
Each stage requires more than three seconds of accumulated acceptable data.
An observed out-of-range sample resets that timer. Missing-data ticks pause it.
The Linux overlay shows the vertical pupil position, the lens-dial indicator,
English adjustment instructions and a progress bar. If a blink interrupts
fitting, the marker stays at its last measured position. After 0.4 seconds
without valid data the marker turns white and the progress bar disappears.
The height guide keeps its last correction arrow, while the IPD guide clears
the dial direction. When a stage succeeds, a blue marker and check remain
visible for 1.5 seconds. The dial uses the three
unweighted animation keys stored on the scene's calibration visualizer and
the reference time-based interpolation. Placement,
optical appearance and calibrated gaze accuracy await an in-headset comparison.

The hosted Windows callback path uses nanomsg PUB/SUB over loopback. The
original client reads a 16-bit port at offset 12 of the module information
record and connects a SUB socket to that port. The Linux host opens the
listener when a client first queries the corresponding eye module. It sends
fresh publications while the module is running and suppresses duplicate
deliveries. At shutdown it closes subscriber connections and releases the ports.
Linux also retires existing subscribers when their module or global context is
destroyed; recreating the same handle requires a new subscription. This is an
explicit Linux ownership policy. The audited original destruction path does not
establish whether its separate PUB transport closes at that point. Stop and
Release retain the connection.
The camera payload contains the 20,000 stereo bytes, sequence, timestamp and
200-byte camera measurement. Each predictor payload contains its six or 30
floats, the stereo image, sequence and timestamp. The original public Eye v2
callback was exercised in camera-only mode. The two prediction subscriptions
were checked through the original ViveSR transport. Independent subscribers
can observe different latest frames. Live headset timing remains unmeasured.

The facial camera module (type 9) exposes the 320,000-byte packed camera
image as field 0 and the signed sequence and timestamp as fields 1 and 2.
The original camera Process loads the three destinations at RVAs 0x33cd
through 0x33d5 and writes both metadata fields at 0x38de through 0x38f5.
The Linux host serves the same fields through multi-data reads and camera
callbacks. Lip predictor callbacks prepend their 27 or 60 weights to the
image and metadata. Both original ViveSR clients received and checked all
three complete facial callback payloads. They also requested the camera
fields out of order and recovered the expected pixels and metadata.

The standalone facial host selects publications from its configured lip
version. A dual-version or shared host selects the newest fresh publication
that contains all requested fields. It compares Linux monotonic publication
times, so a reset of the SDK sequence counter does not delay a new producer.
Camera subscribers receive one copy when both predictors publish the same
sequence, timestamp and pixels. Changed pixels with reused metadata still
produce a callback. Removing the selected publication does not resend an
older preview to an existing subscriber.
The external facial producer can continue serving subscribers while the
eye service is starting.

The standalone Linux callback worker watches the frame directory for atomic renames,
with an 8 ms polling fallback. If the directory is moved or deleted while
a registration is active, the worker retires the old watch. It retries the
configured directory every 250 ms while continuing to poll for fresh frames.
A test replaces the directory, verifies the kernel watch on its new inode,
and receives a publication through the existing registration.
The worker identifies each eye publication by the
opened file's device, inode and monotonic timestamp. Repeated SDK sequence
numbers or equal timestamps can therefore carry distinct updates. Reading an
unchanged publication again does not dispatch another callback. The transport
retains only the latest frame, so replacements during a slow callback can
still coalesce. Unregistering a callback retires its pending dispatches. Registering the same function address again subscribes it to subsequent dispatches.

Eye diagnostics expose the last successful SDK publication with its association
policy, both image IDs, image frame numbers and raw timestamps, the full
wearable source and adjusted timestamps, the SDK sequence and millisecond
timestamp, and the host monotonic time when publication returned. This
historical snapshot can distinguish a reused image pair from a new wearable
sample. A missing full clock header appears as null. The source clocks and
host completion time have distinct meanings. Their difference alone does
not measure photon-to-gaze latency.

When the native SDK detects loss of a hosted runtime connection, its eye
callback registrations expire with the module handles. A callback already
executing may finish. Pending dispatch from its old registration generation
is discarded, including after a new host starts on the same port. Explicit
release and context teardown wait for retiring callbacks outside the context
lock, allowing an in-flight callback to finish its own SDK calls.

During operator-assisted OpenVR collection, the terminal shows tracking improvement codes from the latest fresh SDK eye frame. Enter `refresh` at a target prompt to resample feedback without collecting a point or sending a calibration command. An absent or stale frame is reported as unavailable.

### Restoring a calibration saved by the Linux service

For the normal per-user profile, pass `--save-local` to the OpenVR calibration
client to save the tracker's current calibration after an acknowledged stop and
its configured restore follow-up. This captures the profile active at that
point. If a previous profile was restored during stop, that profile is active.
The manual socket client and the separate calibration console also accept
`save-local` when the tracker is idle and has supplied a profile ID. The socket
client's `status` reports the outcome of the queued retrieval and local save.
The current service includes the host error message with that request's result,
so a missing archive, a checksum mismatch or a write failure can be identified
alongside the raw device status. Reading this diagnostic leaves the result
available to other callers. Older services provide numeric status only. An acknowledged retrieval replaces
the previous snapshot atomically. A profile-ID change during retrieval preserves
the previous snapshot. The Linux state directory is
`$XDG_STATE_HOME/sranipal-linux/calibration`, defaulting to
`~/.local/state/sranipal-linux/calibration`. Filenames use the SHA-256 of the
tracker serial. During a later hosted or standalone API session, a successful
stop looks up this file for the connected serial. An absent, unreadable or invalid
local file completes the stop without restoring a profile; lookup errors remain
available in the result detail. Device retrieval, save and apply failures still
report a follow-up failure. Explicit
restore options take precedence over the per-user profile.

After restarting the eye service, the manual calibration client
(`sranipal-linux-calibrate`) can restore this per-user snapshot directly.
Enter `restore-local` with an idle calibration handle, then `status`.
The service checks the archive against the connected serial and compares its
saved profile ID with the observed device ID. A matching ID or a zero saved
ID produces `unchanged`. A zero saved ID also completes Stop successfully
before the first device ID notification. In this case neither command sends a
profile to the tracker. A differing nonzero saved ID triggers one apply request. An acknowledged result with device status zero confirms acceptance.
A missing archive, an unknown device ID, or a known active calibration prevents
application. On a disconnect during apply, the outcome remains uncertain.

In the calibration console, `retrieve /path/to/profile.json` requests the current calibration blob. When a device profile ID has been observed and stays unchanged during retrieval, the saved Linux v2 archive includes that ID. Its checksum covers the serial, profile ID and blob. When the ID is unavailable or changes during retrieval, the service saves a v1 archive for explicit `apply PATH`.

On a later eye-service run, use `--calibration-api --calibration-restore-archive /path/to/profile.json` alongside the usual device and stream arguments. The v2 archive checksum covers the source tracker serial, profile ID and blob. The service uses that serial for the unit-information check before authorization, including on reconnect. An explicitly configured `--unit-serial` or `--calibration-restore-serial` must agree with the archive. The service retains the checked profile in memory across reconnects. Windows `calibration.setpm` imports still require the operator to supply the source serial. After an acknowledged stop, it compares the saved ID with the observed device ID and applies a differing nonzero saved profile. The result is available after the device's apply acknowledgment. A nonzero saved ID requires an observed device ID to decide whether to restore it. The startup policy below also determines whether the service applies this archive on connection.

The matching-ID and differing-ID paths have been exercised with simulated device replies. Physical persistence and gaze accuracy after restore still require measurements.

For an SDK module that has been started, hosted `GetStatus` follows the
local producer lifecycle while its context remains connected. Streaming eye
and running facial producers report working. A failed producer reports error,
and an orderly shutdown reports idle. A facial module served by the eye host
still follows its own facial frame stream. A hosted calibration-needed query
returns device-unavailable (1023) while the eye service is outside streaming,
leaving the caller's output untouched. These are Linux lifecycle decisions;
the public translation of internal module states is checked against the SDK.


The installer SDK accepts status 1021 (`INVALID_CHANGE`) from the initialize
call for both the camera and the predictor in all four tracking modules. The
eight comparisons are at RVAs 0x73d4, 0x73f6, 0x74f7, 0x7510, 0x7662,
0x7684, 0x776e and 0x7787 in the SDK with SHA-256 prefix 58aaa3ba.
The Linux hosted SDK continues to start and link after that reply. A 1021
reply to the subsequent start command still fails initialization.

For facial status the installer SDK loads the handle at RVA 0x16a04 in
`GetStatus` (RVA 0x7c09). Lip v1 initialization writes the type-10
predictor handle there (RVAs 0x74cf–0x74d9). Linux uses that predictor
global even for a v2-only client; it does not substitute the v2 predictor.
Before legacy initialization, that stored handle is zero, as in the source.

In hosted mode, selectors other than 0 and 1 query handle zero, as the original
GetStatus dispatch does. A status-bearing error reply still updates the mapped
status and returns the peer error. Cold calls return -2 before null-pointer or
selector handling, and initialized null-output calls return 1004 without a
query. The full original GetStatus and GetModuleInfo instructions were compared
over 1,280 controlled cases with response transport stubbed. See
`evidence/sdk-status-dispatch-conformance.json`; Linux loopback tests cover
handle-zero initialize/start/stop/destroy and error-bearing records. Original
shared-family handle lifetimes were subsequently compared over 214 scenarios
and 500 calls in `evidence/sdk-status-lifetime-conformance.json`.

The runtime's standard module output APIs distinguish logical state from
producer availability. `GetMultiData` requires running state 2 and otherwise
returns -1 for a valid module. `GetMultiDataSize` returns -1 only in newly
created state 0. Linux retains declared sizes for initialized, stopped and
released modules. The reference releases output buffers on Release without a
corresponding size-query guard, so released-buffer contents are not a portable
contract to reproduce.
Invalid handles return 1011 and an absent global context returns -2. Error
replies to both wire commands contain only the six-byte sequence/status header.
These state gates and reply boundaries were checked by executing the original
API/runtime instructions with controlled module buffers and allocation stubs;
see `evidence/runtime-output-lifecycle-conformance.json`.

Generation checks and split-read rejection remain explicit Linux policies,
using status 13 for unavailable or interrupted data. The real eye producer now
feeds independent hosted camera/predictor histories and snapshots, sharing only
raw inference with the continuous stream. Running hosted eye getters retain
cached output without applying the continuous file freshness limit, including
across a producer recovery until a new sample arrives. The host pauses reads
while the physical producer is unavailable. Real facial producers also use
dedicated hosted snapshots. External facial availability requires a fresh
accepted raw-input event; disconnect clears availability, and another physical
source identity is rejected. Explicit file-adapter hosts retain continuous
files and their freshness policy. See
`evidence/hosted-prediction-ownership-plan.json` for queue scheduling and remaining
facial, callback and physical-lifecycle differences.

In the installer SDK, a negative IsViveProEye result skips prediction module
creation, initialization, start and linking for both eye versions. Camera
availability property 14 is still required. The v1 and v2 creation branches
are at RVAs 0x739f and 0x762b. Their polling getters take the camera-only
branches at 0x7dd0 and 0x7fe5, writing verbose measurements, sequence and
timestamp. The caller's no-user byte and v2 expression fields survive.

The Linux hosted client samples its configured headset identity during each
eye version's initialization and retains that decision until release. A
negative decision activates camera-only polling. It reads the camera
measurements from the auxiliary section published by the hosted service.
When HID identity is unavailable and delegated to the frame producer, Linux
retains the prediction path so a producer can start before its first frame.
The host continues processing incoming images. This SDK routing change covers
module lifecycle and polling; physical identity and callback behavior for the
camera-only path still require validation.

The hosted v1 and v2 camera-only callbacks use the same publication's
pre-prediction camera measurements. The Windows callbacks set the SDK
no-user byte to the low bit of the two per-eye validity masks ORed together.
V2 retains its previous callback expression fields while prediction is
inactive. This differs from camera-only polling, which preserves the caller's
no-user byte. The isolated reference check covers 2,048 validity combinations
across the two callbacks and checks that all other struct bytes survive the
conditional update. A native callback test also exercises a change from
prediction to camera-only publication. Live callback timing remains unverified.


If the OpenVR presenter fails to show, move, or hide a target while calibration
is known to be active, the terminal offers an explicit stop. Enter leaves the
handle active for inspection. Choosing cancel sends one stop and waits for its
result. If the tracker rejects a collection and hiding the target also fails,
the client reports the device and SDK codes along with the overlay error.
A missing or mismatched device reply still leaves the outcome uncertain.


The legacy SDK and headset dashboard share
`$XDG_CONFIG_HOME/sranipal-linux/SRanipalConfig.ini` (normally
`~/.config/sranipal-linux/SRanipalConfig.ini`). Set
`SRANIPAL_LINUX_USER_CONFIG` to select an existing INI in both processes.
The installer template sets all three eye-tracking choices to zero. The same
defaults apply on Linux before the wearer makes a choice. The file is created
when a choice is saved. Updates preserve other settings and the original file encoding.

Legacy `Initial(0)` launches the headset prompt when `[UserConfig] AcceptEULA`
differs from 1. It waits for the prompt to close and rereads the file.
An unaccepted choice returns SDK status 1035. If accepted, `EnableEyeTracking`
must equal 1 to proceed, otherwise the SDK returns 1034. `Initial(2)` follows
the separate v2 initialization path. Calibration initialization independently
refreshes the enable flag. Getters use that cached value, and
`SRANIPAL_LINUX_EYE_ENABLED=0` can also disable them.
Windows SDK and dashboard reference checks

The desktop host also checks `EnableEyeTracking` every two seconds. A disabled
setting stops the registered eye camera (11) and legacy eye predictor (12).
A missing key and the Windows sentinel value 2 both mean disabled to the
desktop service. It retains clients' module handles and ownership. The v2
predictor (14) keeps its own module state, but its camera data can become
unavailable when the shared camera stops. Facial modules continue running.
Re-enabling permits an SDK client to start the stopped modules again.
The separate Linux producer can continue publishing direct tracking frames.
Windows service settings loop


Both tracking launchers accept `--runtime-config /path/to/SRanipalConfig.ini`
as an alternative to `--runtime-ports MASTER ALIVE`. They read the decimal
`PortMaster` and `PortAlive` values from `[RuntimeConfig]` once at argument
parsing. The installer template specifies 1000 and 1001. The listeners bind
to IPv4 loopback. If the host reserves those low ports, use an INI with high
ports or pass `--runtime-ports 0 0` for automatic selection. The config
option selects only these ports; Linux starts
its own service and uses its usual device settings. For combined eye and
facial tracking select this option on the eye launcher and use the same frame
directory for the facial producer.


SDK clients can select the same fixed loopback port pair by setting
`SRANIPAL_LINUX_RUNTIME_CONFIG` to the INI path. The native library reads the
file when opening a new context. Both ports must be distinct decimal values
from 1 through 65535. For automatically assigned ports, use endpoint discovery.
An explicit `SRANIPAL_LINUX_MASTER_PORT` takes precedence over the INI, and the
INI takes precedence over endpoint discovery and on-demand activation.
The user settings file remains independently selectable through
`SRANIPAL_LINUX_USER_CONFIG`.

When tracking has started but the local calibration socket, master port, or
liveness port fails to start, the eye launcher requests its normal ordered
unsubscribe and waits up to the configured shutdown deadline for acknowledgments.
The startup error is reported even when teardown succeeds. If teardown also
fails, the error message includes both failures and the transport is closed.

## Calibration profiles on connection and after a change

The hosted Python eye service and its `--calibration-api` mode default to
`--startup-calibration saved-profile`. The standalone Rust producer selects startup
restore separately with `--restore-calibration`. The combined `./start-tracking`
launcher accepts the same option and passes `saved-profile` to its hosted eye service.
Its default startup policy is `off`. After the USB handshake identifies
the tracker, the service loads the archive for that serial. A saved nonzero
profile ID requires a device ID notification (3220). Equal IDs proceed
directly to the eye stream subscriptions. When they differ, the service sends
the opaque profile in command 1110 and waits for the matching acknowledgment
before subscribing. A missing or zero local profile preserves the calibration
already on the headset. A corrupt archive, mismatched serial, or missing
required device ID fails startup and reports the cause. The USB session's
request timeout also bounds the wait for an ID.

If the tracker explicitly rejects the profile upload, startup records
`rejected` and the raw device status, keeps the saved archive, and continues
with gaze using the calibration already on the tracker. A malformed or
missing upload reply still leaves the write unresolved. Seven original Windows
service error paths logged the apply failure and reached the next connection
setup call. Windows profile synchronization

The optional `--startup-calibration reference` reproduces an additional Windows
branch. When the local profile is absent or its ID is zero and the device
reports a nonzero ID, the runtime sends calibration Start (1010), waits for
success, then sends Stop (1020). Windows labels this path as clearing the
on-device calibration. Selecting this mode can remove the headset's existing
calibration. If the matching Stop reply has an empty payload and status
`0x20000508`, the Windows Stop handler reports that calibration has not
been started. Linux records `stop_reported_inactive`, retains the raw status,
and subscribes to gaze. The profile contents remain unverified. A generic
refusal, malformed reply, or missed deadline leaves the earlier Start
unresolved and suppresses further writes. The ordinary hardware capture and
standalone service default to `off`. The `--calibration-no-local-profile` setting also disables startup
synchronization. An explicit archive or Windows profile retains its source
serial check. The supervisor does not replay a startup calibration write
whose acknowledgment was lost.

For the per-user profile, the running calibration API watches changed
nonzero IDs. When the archive differs, it retrieves the current opaque bytes
(1100). A successful reply and a stable notification generation are required
before the new archive replaces the previous one. An update can occur during
a calibration. Queued SDK commands wait for the profile read while gaze
continues. A changed profile that arrives with a Stop acknowledgment is
resolved before the post-stop archive comparison. Explicitly imported
profiles remain the caller's selected restore source. Diagnostics expose the
startup outcome, whether a profile save is pending, and its last error.

The binary comparison covers
36 combinations of zero, matching, and differing IDs using the original
decision instructions. The [lifecycle tests](../tests/test_calibration_profile_lifecycle.py)
send framed replies and notifications through the Linux service, calibrate,
replace the archive, reconnect, restore it, and verify the first gaze frame.
A repeatable change in angular error and profile retention after power cycling
still require tests on the headset.

### Recovering a lost calibration profile read

Calibration profile retrieval (opcode 1100) reads the tracker's current blob.
A timed-out or malformed read leaves the local archive intact and preserves
the calibration mode in effect when the request was issued. The console reports
the read error. A caller using `save-local` can inspect the result, release an
idle handle, or request a fresh snapshot. A late reply from an earlier request
cannot supply the new snapshot. An explicit save of the current profile
generation also clears a previous background retrieval error so a later stop
can use the recovered profile.

The service still treats a lost point collection, start, stop, lens change or
profile application as uncertain. A profile read failure does not settle a
different operation's device state.

### Eye tracking settings and calibration dashboard

Install the project with its `images` extra and build the native SDK and
OpenXR overlay helper. With the VR runtime running, open the dashboard from
the checkout with `.venv/bin/sranipal-linux-dashboard`. It selects OpenXR
when Monado is the active OpenXR runtime. On an installed system use
`sranipal-linux-dashboard`. Either controller can point at a control and
click the trigger. On Monado, **Close** dismisses the panel.

The dashboard uses Pango, Cairo and Fontconfig to display the selected Steam
language. Install fonts covering its script, such as Noto CJK for Chinese,
Japanese or Korean. If the shaping libraries are unavailable, the dashboard
and consent prompt display English using OpenCV's built-in font. The
information link still opens HTC's page for the user's Steam region.
The wheel includes native text for all 18 supported
languages. To use the original control captions from a local 1.3.1.1
installation, run `tools/import_dashboard_labels.py` with the extracted
`SRanipal` directory through the project Python interpreter. The import
applies to the current Linux user. The consent notice describes the Linux runtime.

**Use eye tracking** opens a separate first-use prompt. **Learn more**
opens HTC's regional information page using the Steam client's language.
The 18 language routes match both Windows companions. A missing or
unrecognized Steam language uses the English route. With the checkbox clear, **Later**
records that you saw the prompt and leaves tracking disabled. With the box
checked, **Later** saves the choice and enables eye tracking. **Calibrate now**
saves the same choice and opens the dashboard, where **Calibrate** starts the
procedure. On later visits the switch changes the enable setting directly.

SteamVR users can also register a dashboard tab once:

```sh
sranipal-linux-dashboard --register
```

Registration writes a per-user manifest under
`$XDG_DATA_HOME/sranipal-linux/dashboard.vrmanifest`, registers the installed
executable with SteamVR, enables automatic launch and opens the overlay process.
`--unregister` removes the registration. To use specific native libraries,
pass `--sdk-library /absolute/path/to/libSRanipal.so` and
`--library /absolute/path/to/libopenvr_api.so` during registration.
The service installation and native SDK activation settings used by other eye
clients apply here as well. The dashboard can be run in the foreground with
`sranipal-linux-dashboard`.

Choose **VIVE Pro Eye Calibration Dashboard** on the SteamVR dashboard.
**Calibrate** hides the panel automatically on Monado. On SteamVR it prompts
you to close the system dashboard before the fitting
guide opens. In the Windows dashboard scene the button invokes
`ShowBackground`, `DisableDashboardInput` and `ShowCalibration` within the
dashboard process. Linux uses its separate SDK fitting presenter, which treats
a visible SteamVR dashboard as a cancellation. The explicit close aligns that
presenter with SteamVR's dashboard visibility API.
The dashboard calls the Linux SDK's synchronous
`LaunchEyeCalibration` in a worker and displays signed SDK failure codes.
After success it returns to the evaluation page. **Test tracking** opens that
page directly. A fresh valid Eye v2 combined ray is intersected with the
displayed panel. On SteamVR the compositor supplies the intersection. On
Monado the dashboard projects the same ray into the head-relative OpenXR
quad. A hit selects one of the nine dots. Hitting empty space clears the
previous selection, while an unavailable ray leaves the selection unchanged.

The evaluation page keeps polling through a missing frame. If its SDK
registration ends because the tracking host exits, the open page reconnects
in the background and resumes on fresh gaze. Failed attempts are spaced at
least one second apart. Closing evaluation releases a registration that
finishes during shutdown. A loopback trial replaced the Rust host while the
same dashboard was open and observed the gaze change from the first host's
target to the replacement's target. [Dashboard recovery test](../tests/test_dashboard_host_recovery.py)

The last confirmed calibration time is kept in the Linux user's state
directory. If local history is absent, the dashboard can read `CalibrationLog`
from the Windows INI selected by `SRANIPAL_LINUX_USER_CONFIG`. The original
manifest and managed dashboard code established the application key, success
transition and local-time date format. The serialized scene supplied the nine
evaluation dot centers. The native dashboard follows the user's Steam language.
An isolated Monado run used a Japanese Steam profile and compared the
agreement link against an English reference at the same headset pose. Both
eyes of the SDK-spawned prompt matched the Japanese link. The simulated
controllers confirmed consent and selected Calibrate now, returning focus
to the existing dashboard. A subsequent SDK client read frame 77 without
another prompt, and a controller closed the dashboard while HelloXR stayed
focused. Repeat this with `tools/verify_monado_overlay.sh --dashboard` and
a Khronos `hello_xr` executable. Physical checks of headset readability,
SteamVR registration, controller pointing and gaze alignment remain open.
Reference dashboard checks ·
Monado first-use trial ·
Steam language routes
