# SRanipal runtime feature-parity target

The completed tool must require no original HTC/Tobii host executable binaries.
Install the model files locally as described in [model setup](../MODELS.md).

Both lip numerical versions, both eye expression versions and the camera's
eighteen gaze filters, measurement record conversion, timestamp arithmetic,
packed-image preprocessing, model loading and complete graph execution now have
opt-in Rust backends. USB/service framing and pending-request ownership also have
a Rust backend. Wearable, foveated and image event decoding, their source-record
projection and limited-image pixel sampling now also have a Rust backend.
Pending image buffers, sequence pairing and optional host-arrival expiry are
also Rust-owned when selected. Actual usbfs/hidraw I/O, fd/URB ownership and
the HTC keepalive worker now have separate opt-in Rust backends, validated
offline with injected transports and kernel adapters. V4L2 image acquisition
now also has an opt-in Rust backend with native camera identity, mmap ownership,
frame selection and timestamps. Facial UVC extension parsing, report negotiation,
sensor commands, packing queries and their capture lifecycle now have a separate
opt-in Rust backend too. Source comparisons and injected-kernel tests pass;
facial camera discovery/probing, stable identity and reconnect selection now
also have an opt-in Rust backend. The standalone Rust facial producer now handles acquisition, both SDK histories,
identity-bound reopen and publication to the shared ViveSR host. SDK and
VRCFaceTracking replay results are in the [Rust migration report](RUST-MIGRATION.md#standalone-rust-facial-runtime).
Rust facial capture still needs a physical trial. The Rust eye replay now
converts recorded wearable and camera events into both SDK versions, including
pupils, gaze, fractional eyelids and preview images. A native streaming loop
also handles USB fragments and clock sampling for an established eye session.
Both SDK versions read its output offline across clock loss and recovery.
The native driver also handles acknowledged shutdown. In eight simulated
shutdown scenarios it matched Python's outgoing USB messages and both SDK
getters' frame availability. The default `./start-tracking` launcher uses
the Python eye service and combined ViveSR host. Shutdown comparison.
Eye SDK replay and stream comparison.
Standalone Rust wearable acquisition covers HTC status wake-up, USB discovery,
frame publication, acknowledged shutdown and reconnect to a verified unit.
In simulation both SDK versions stayed registered across node renumbering.
They returned status 13 during the gap and received no frames from a replacement
at the original port. An isolated VRCFaceTracking module also read native gaze.
[Native producer trials](RUST-MIGRATION.md#standalone-rust-wearable-eye-producer).
The camera-enabled Python host can now use the Rust predictor to publish
independent fractional eyelid positions, the expression weights and the eye
preview through both SDK versions. This path uses the same model weights as
the Python implementation. Its headset test remains pending.
[Hosted camera prediction](RUST-MIGRATION.md#hosted-camera-based-eye-prediction).
Earlier protocol replay compared the initial gaze frames to the Python service.
Wearable startup comparison.
The platform eye service can run its startup metadata sequence in Rust,
including serial binding, required integration properties, tracker state and
stream discovery. Metadata comparison.

Standalone Rust wearable startup can restore the gaze rate saved for the
identified headset, after calibration and before gaze subscription. Both eye
SDK getters read the same first frame as Python in the simulated trials that
reached streaming. The actual rate after a hardware change still needs a headset
measurement. Gaze-rate startup trials.

The standalone Rust eye producer executes SDK calibration on its streaming
USB connection. The compiled Linux SDK completed a five-target calibration
against a simulated device and received the expected error for a rejected
point. The bundled presenter runs in Python. In the tested Wine profiles both
original Windows SDKs returned 1025 from `EyeCalibration_Initial` before
contacting the host. Their lower-level ViveSR camera clients could send the
calibration properties and receive replies. Headset-visible targets and
physical angular accuracy still require measurement. Native device calibration

Linux calibration archive storage, Windows profile import and serial-bound
restore decisions have a Rust implementation. The standalone eye runtime can
restore a saved v2 profile before gaze subscription. Simulated reconnects
verified that Python and Rust can use each other's archives, and that the SDK
receives the result of the stop-time restore. [Profile persistence and startup](RUST-MIGRATION.md#saved-calibration-profiles-and-reconnect).

The standalone Rust model evaluator is offline only; live Rust migration
validation is still required. Clock sample history, offset selection and USB clock
request/reply codecs have a Rust backend. The eye service can select native
clock scheduling, SDK retries and wearable freshness checks. With native USB
and the system clock, Rust timestamps both ends of each transfer. Physical
timestamp accuracy and recovery still need verification. Offline clock checks
USB metadata/identity decoding and local query/probe/channel startup state now
also have a Rust backend. The eye service can select native USB/HID discovery
and identity-bound reconnect decisions. During a simulated USB removal,
one VRCFaceTracking module process invalidated stale eye values and received
fresh binocular gaze when the same unit returned on a new node. A second
trial verified that the same module continued sending changing synthetic
mouth values while eye data was unavailable. Two-channel recovery.
SDK recovery and unit identity
and module recovery. See
[the migration plan](RUST-MIGRATION.md) for implementation and acceptance gates.
The tables track what the supplied
Windows artifacts, offline comparisons and physical headset trials establish
for each capability.

The standalone Rust SDK host supports per-version eye prediction bypass and
independent scheduling of the legacy and v2 predictors. Both original Windows
ViveSR clients observed the same queued preview, timestamp and weights as the
Python implementation after a predictor resumed. The continuous gaze stream
and the other predictor kept updating. The SDK camera now retains its own
gaze filter history over Stop/Start. Its sensitivity can be changed while
continuous tracking keeps its original gaze. Both wearable and stereo
acquisition have independent camera output. Physical verification of the
standalone producer remains open.
Camera lifecycle and gaze comparisons ·
Hosted predictor scheduling ·
Predictor control comparisons

## Remaining work in priority order

On 2026-11-14 a physical Vive Pro Eye camera trial published 1,784 sampled
SDK frames at 119.41 Hz. Both eyes supplied changing images: 895 image updates
per eye and 894 pixel changes, with no image/wearable decoding rejections.
The VRCFaceTracking module matched fractional openness in 34 left-eye and
42 right-eye updates. The original weights are present and the camera-to-model
to-SDK-to-module path now works. The user subsequently confirmed gradual avatar
eyelids and improved VR performance alongside working gaze and mouth tracking.
See camera/eyelid trial
and subsequent live observation.

The first camera trial did not meet the held-partial-closure criterion: its
longest intermediate intervals were 204 ms left and 191 ms right against a
500 ms requirement. The later user confirmation is a separate observation;
it does not retroactively pass that test, establish anatomical side identity,
or measure angular accuracy. Source-matching presence resets, warmup and
adaptive thresholds can clamp openness. Per-prediction diagnostics now expose
raw model values, measured validity, threshold state and branch counts to
identify any recurring quality issue. Optional private JSONL traces retain
these values without camera images.

The platform service's limited-image callback requests USB stream 0x50b.
The previous launcher incorrectly reused the direct engine's 0x508 mapping,
which the headset rejected as unauthorized. The corrected request path is
checked by a 24-case original callback-to-builder comparison and by the live
camera trial. Startup also includes the source-checked PPU state stage and
scoped image unlock/subscribe/relock. The observed PPU state was disabled,
so no PPU authorization was needed in that trial. A repeat after power cycling
and physical reconnect remain open. See
platform subscription,
PPU startup,
feature authorization and
subscription scope.

The continuous launcher defaults to wearable gaze and binary blinks;
`--eye-images` enables camera-based eyelids and expressions. Both service CLIs
limit default BLAS use to four available CPUs before NumPy import, preserving
user overrides. The eye model now caches only the raw CNN result for an
identical image with unchanged model/preprocessing; numerical history still
advances on every measurement. The hardware trial repeated the same pair in
890 of 1,785 model calls. The cache removes that duplicate work without
changing tracking values; its live performance benefit still needs measurement.

An active tracking session can now be checked for a simultaneous 500 ms
bilateral half closure using its published Eye v2 frames. A portable public
SDK reader applies the same gesture checks to the original Windows DLL or
the rebuilt Linux library. The [eyelid test instructions](first-hardware-test.md)
describe the host and module trials. On the same scripted input, the
three public SDKs agreed across
137 polls each. The module replay
measured a 500 ms bilateral hold across 36 distinguishable SDK frames.
The physical result remains open.

Independent-wink and held-partial-closure tests are available. Directed
left-only/right-only winks check side identity when the operator follows the
instructions. Both-side winks alone detect duplicated signals but cannot prove
anatomical side identity. Physical reconnect remains unverified; simulated
identity-bound recovery preserves SDK ports/contexts, predictor settings,
model/history and status scheduling while replacing USB/timing/image buffers.
See runtime recovery and
prediction continuity.

The Ctrl+C failure in the camera-trial terminal output was traced to an
interrupt closing the service link inside an operation before the launcher
could unsubscribe. The eye CLI now defers SIGINT shutdown to an operation
boundary. Synthetic real-signal tests cover bulk reads, publication and a
second interrupt during unsubscribe; acknowledgments complete, while actual
transport errors and rejected unsubscribe requests remain failures. Normal
physical shutdown still needs a repeat during an ordinary session.

Facial-only runtime recovery now also retains the listening ports, registered
SDK contexts, module handles and callback sockets while the same camera is
reopened. Native Lip v1/v2 clients resume without another initialization call.
Generation checks reject reads spanning producer replacement, and camera
callback deduplication resets for a new producer. Independent facial output
continues across eye replacement. This has simulated loopback/native coverage;
physical reconnect and the original facial worker's complete recovery behavior
remain unverified. See facial recovery.

Same-camera recovery also retains the facial model and both versions' numerical
histories. Previously a capture failure restarted expression warmup and adaptive
thresholds even though the SDK session survived. The original prediction module
retains those histories through Stop/Start; 480 emulated reference frames confirm
unchanged outputs and state through repeated lifecycle calls. Linux recovery
matches uninterrupted processing over 290 synthetic frames per SDK mode, while
rechecking camera identity and packing and reopening capture resources. A new
service run still starts with fresh histories. This does not establish the full
Windows camera-reconnect policy or physical recovery. See
facial prediction continuity.

Calibration Stop now matches the original branch that treats a failed local
profile lookup as unavailable after the device acknowledges Stop. Corrupt,
unreadable or wrong-tracker archives therefore no longer turn that completed
stop into an unrelated failure. Actual device, retrieval, save and apply errors
remain failures, and explicit/startup restore validation remains strict. See
stop lookup verification.

Hosted SDK `GetStatus` now preserves the original selector dispatch: selectors
other than 0/1 query module handle zero. The returned module state is mapped even
when the peer returns an error, and that error remains the function result.
The original SDK and client instructions were exercised over 1,280 controlled
cases, including cold/null precedence. Linux loopback tests cover handle-zero
lifecycle changes and status-bearing error replies; standalone frame reading
retains its documented selector validation. This does not resolve the original
SDK's shared-family handle lifetime or uninitialized-client behavior. See
status dispatch comparison.

Calibration and fixation measurement use a native OpenXR overlay on Monado.
In an isolated compositor the public SDK completed fitting, five-point
collection and profile retrieval with a simulated USB tracker. The two eye
views showed all five targets and an upright fitting cue while the foreground
application retained focus. A renderer stall during the target hold stopped
calibration before the tracker collected the point. Physical target
visibility, lens spacing and the change in angular gaze error after
calibration still need measurement on the Vive Pro Eye.
Compositor and SDK results ·
Frame timing and failure tests ·
[Headset trial](first-hardware-test.md#monado-with-xrizer)

The SDK lifecycle now retains module IDs after Release, repeats the reference
startup sequence on repeated Initial, and follows the original shared status
handles and rollback order. Runtime modules are global by type; Start/Stop
ownership is a set of PIDs, not a count of SDK versions or connections. An
explicit wire DestroyContext resets the global registry; ordinary EOF and
library unload do not send that command. A bounded audit found no client-PID
reaper in the inspected runtime registration, receive-error and process-monitor
paths; this is not proof about every plugin or external service. See the
disconnect audit.
Controlled original entrypoint results are retained in
SDK lifetime comparison and
global module evidence.

The combined host can now use the Rust registry for both camera families.
Two compiled Linux SDK processes shared the eye camera and predictor in
an offline replay. Releasing one client preserved the other client's
two-part eye read and subsequent frames. Both Windows SDK builds exercised
the Rust-backed host under Wine, and the VRCFaceTracking module received
eye and facial outputs together while a second application opened and
released both trackers in replay.
Registry comparison and
client results.

The callback sender for all six hosted modules can also run in Rust. Both
Windows client builds received callback data matching all fields returned
by their polling API, including complete eye and facial preview images.
The two public eye callback versions also preserved the order of consecutive
publications with repeated sequence numbers. Hardware timing for this native
path still needs measurement. Callback comparison.

Rust can decode SDK polling requests and construct size and data replies
for eye and facial fields. Both original Windows SDK builds drove these
requests against the Linux host in an offline comparison. The compiled Linux
SDK also read complete 320 KB facial images through both lip API versions.
Polling results.

The Rust host option also handles contexts, module lifecycle, links, properties
and module information on the master port. Both original Windows SDK builds
received byte-identical replies from the Python and Rust codecs throughout
a 120-request offline session. Control and lifecycle comparison.

With the Rust host selected, Rust accepts loopback connections and publishes the
port record used by the Linux SDK and VRCFaceTracking module. It handles the
master request/reply exchange and liveness probes. Python dispatches the
decoded operations to the tracking services. Transport and discovery comparison.

The separate `sranipal-host` executable handles SDK discovery, module lifecycle,
polling and callbacks for native eye and facial producers. The rebuilt Linux
bridge can read tracking values and previews together over the master socket.
In replay the VRCFaceTracking module received changing gaze, fractional eyelids
and mouth shapes with only the discovery record in its frame directory.
SDK clients can change the eye camera's gaze sensitivity, read its
pupil-based calibration recommendation and request a hardware clock sample.
SDK calibration commands can reach either the Python eye producer or the
standalone Rust producer. The native USB acquisition loop now supports optional
stereo images, feeds the model and delivers independent fractional eyelids to
VRCFaceTracking in simulation. The real headset must still accept the native
image subscription and demonstrate sustained tracking and reconnect.
[Standalone stereo eye acquisition](RUST-MIGRATION.md#standalone-stereo-eye-acquisition).
[Standalone camera controls and compatibility checks](RUST-MIGRATION.md#eye-camera-controls).

File-backed producers can deliver all six SDK callbacks through Rust. Both
original Windows SDK builds also passed the same byte comparisons on the
default Python host with the Rust build directory hidden. File callback comparison.

Hosted standard eye/lip getters now retrieve the actual module fields over IPC.
A stopped shared eye camera therefore prevents polling and native callbacks
from returning an independently published frame. The logical state gate returns
the source's `-1`; size queries reject only the newly created state. Both data
and size errors return the original six-byte sequence/status reply. These gates
and error forwarding were executed in the original API/runtime instructions;
see output lifecycle comparison.
Split camera/predictor reads
reject intervening lifecycle or producer changes. Explicit Linux frame/capability
extensions remain independent interfaces. Response sizes are bounded; after a
predictor error the eye getter preserves valid camera data without reproducing
the original's uninitialized stack writes. See the
getter contract. Physical worker
scheduling, callback cadence and full process-exit behavior still need comparison.
The earlier validation record
covers 214 original SDK scenarios and 500 calls, plus the 1,080-test offline suite;
it does not replace the remaining headset trials.

Hosted eye modules now own their camera filtering, independent v1/v2 prediction
histories, bounded pending-input queues and immutable output snapshots. Stop
freezes the affected history while linked input can still queue; Start resumes
one retained input. Actual prediction Initialize creates fresh numerical history,
and Destroy retires the instance. Camera filters survive Release/Initialize.
Continuous Linux output keeps its separate history and shared model inference.
Eye polling and subscriptions use these snapshots instead of the continuous files.
Facial camera 9 and predictors 10/15 now have the same independent ownership,
with the source-specific difference that lip history survives actual Initialize.
The camera counter survives Stop/Release/Initialize and resets on destruction.
The normal combined launcher sends matching packed images and raw model values
over a bounded same-user event socket to the eye host; standalone facial hosts
attach directly. Both SDK versions read their dedicated snapshots. The
ownership plan records the
source constraints, implementation dependencies and acceptance criteria.
The worker audit establishes bounded
input queues, retained output across Stop, and independent prediction histories.
An additional 240 original eye frames confirm history retention across Stop/Start;
actual Eye Initial allocates fresh history. The Linux scheduler processes one
input per linked delivery or real Start; it does not reproduce Windows thread
interleavings or guarantee the original callback cadence.
Raw-inference entrypoints now allow each numerical instance to consume a shared
model result without evaluating it again. The image/raw paths agree over 755
synthetic frames, and the complete configured suite passes 1,095 tests with no
skips at that checkpoint. See raw-stage validation.

Native hosted callbacks now use the existing camera and predictor subscription
streams. Camera events dispatch current gaze with cached prediction values;
predictor events update the cache only. An unchanged predictor does not suppress
camera delivery, and identical camera metadata can still produce another callback.
This differs from polling a stopped predictor, which returns an error. The
original callback comparison
executes both versions' handlers. The Linux SDK now waits for the runtime's
module-info reply on the first registration and returns a camera or predictor
error to the caller. The subscriber socket connects separately. Partial
success, duplicate callbacks and retirement of the shared camera handler were
compared over 66 operations on each of two Windows SDK/client pairs.
Registration and retirement evidence.

For hosted eye and facial modules, each successful publication now wakes
subscribers directly. Each connected reader retains up to 16 pending results
in order, including distinct publications with the same SDK sequence number.
A slow reader drops its own oldest backlog when full. File-only sources use
the existing latest-frame readout. In an offline test under Wine, the original
v1 and v2 public callbacks in both supported SDK builds each received all
eight ordered camera samples with their expected timestamps and gaze. On the
same burst, the previous host delivered one sample to the installer's v2
callback. Physical scheduling and overload behavior remain unverified.
Windows callback delivery comparison.

The integrated eye ownership and callback changes pass the complete configured
1,132-test suite with no skips. Tests cover independent histories, lifecycle
queues, settings isolation, producer recovery and subscriber retirement races.
The earlier intermittent numerical-test failure remains unexplained and is
retained separately. See integration validation.
The facial integration is recorded separately in
facial ownership validation.

Module 0.1.8 reads both channels from the combined Linux runtime when only
its port announcement is shared with VRCFaceTracking. In offline replay,
each host backend delivered 54 updates matching eight eye fields and 51
facial shapes in the same module process. Facial output continued after eye
input stopped. The same client recovered wearable gaze after facial input
stopped. Stereo preview and fractional eyelids were also checked against the
specific camera input consumed by the eye predictor.
Joint replay · Eye replay

Priority follows the path from powering on a Vive Pro Eye to receiving reliable data in an application. The reference is the 1.3.1.1 installer, its bundled Tobii 1.16.36.0 service, and the separately identified consumer SDK. A synthetic match establishes behavior at the tested boundary. Live equivalence requires measurements from the device.

| Rank | Capability | What still needs to be delivered or demonstrated |
| ---: | --- | --- |
| 1 | Independent cold startup and acquisition | Two Vive Pro Eye trials negotiated protocol 65544 and acknowledged wearable gaze. The tracker denied the limited-image stream with `0x20000505` in both runs. A subsequent wearable-only trial published 1,797 frames at 120 Hz and passed binocular gaze and per-eye blink checks. A 60-second run delivered simultaneous wearable and lower-face output. The corrected 0x50b camera trial subsequently delivered changing stereo images at 60 Hz. A repeat after power cycling remains open; the observed PPU state required no authorization. |
| 2 | Accurate, time-aligned live eye output | Validate left/right identity, coordinate conventions, pupil units, invalid samples, gaze direction and the timing of measured gaze relative to each image. Compare both eyes and combined gaze with Windows on known targets, including tracking loss and reacquisition. |
| 3 | User calibration and persistence | Complete stop/result handling, error recovery and quality feedback. Verify target presentation, lens/IPD settings, profile restore after restart, and the change in angular error after calibration. |
| 4 | Real-time eye expressions and delivery | Live fractional openness and changing wide/squeeze values reach the module; the user reports gradual avatar eyelids. Verify individual gestures and side identity against Windows, repeat the held-partial-closure check, and measure latency/CPU after duplicate-inference caching. |
| 5 | Device and service lifecycle | Validate on-demand systemd startup on a tracking host and exercise USB unplug/replug, power loss during calibration, resubscription, and callback teardown on device. Linux SDK endpoint discovery and host-loss handling cover part of this path. |
| 6 | Public SDK behavior and controls | All 25 audited export names exist. Selector 4 uses FacialDriverModule (type 13), whose factory is absent from the installer. The SDK lifecycle is implemented and tested with a simulated capable peer. An external driver installation would be needed to compare its active effects. Verify callback cadence, status/error transitions, device capabilities, sensitivity and image delivery with consumer applications. Validate convergence according to what each original interface actually exposes. |
| 7 | Separate lower-face tracker | The VIVE Facial Tracker sustained 60.28 Hz in a 60-second trial with the eye producer active. Verify reacquisition and expression accuracy across individual gestures and a Windows reference. |
| 8 | VRCFaceTracking integration | The installed VRCFaceTracking 6.0 module process delivered 1,281 updates matching binocular gaze and lower-face values together on hardware. The full desktop matched synthetic gaze/eyelid/jaw OSC and 713 live facial OSC updates. The actual Steam session initialized both channels after repairing native-library dependencies and sharing the producer frame directory, with both SRanipal packages installed. The user confirmed gaze, mouth and gradual eyelids in VRChat. Quantitative gaze/eyelid OSC comparison and hardware reconnect remain open. |

| Required capability | Current implementation | Remaining implementation/verification |
|---|---|---|
| Device discovery and identity | Sysfs inventory, HTC HID and Tobii USB selection, topology and serial checks. A Vive Pro Eye on firmware 2.41.0-942e3e4 delivered timed wearable data using ctrl1. | Repeat after power loss and verify physical reconnect and multi-headset selection. |
| Startup, authentication and power ownership | On one headset the HTC status request and 12 keepalive responses brought up the Tobii USB interface. The launcher maintains this exchange through acquisition. The corrected platform subscription delivered changing stereo images on hardware. Protocol requests have offline reference coverage. | Verify repeatability after a power cycle and physical reconnect. |
| USB request/response and streaming | Channel open/close, outbound fragmentation and incremental inbound dispatch are checked against the installer. The platform-service backend maintains four 16 KiB bulk input requests. Physical wearable output reached 120 Hz; the camera trial delivered changing stereo images near 60 Hz with no decoding rejections. | Compare actual cadence and latency with Windows. Validate concurrent channel use and physical reconnect. |
| Per-eye gaze/pupil/openness readout | One headset supplied gaze, pupil diameter and position, and openness at 120 Hz. In the module trial, both gaze directions were valid in 912 of 1,136 samples with both eyes reported open (80.3%). | Measure angular error and precision at the five known targets on Linux and Windows with the same headset fit. |
| Combined gaze and convergence | Source-checked service, 64-bit engine and HTC numeric conversion stages; optional separate Tobii convergence observation | Verify complete scheduling, field support, convergence units and live geometry; HTC conversion leaves its SDK convergence fields untouched |
| Eye expressions | Original model/preprocessing and numerical stage; changing stereo images at 60 Hz, SDK output near 120 Hz, fractional module matches, and user-confirmed gradual avatar eyelids | Quantify gesture fidelity/side identity, held closure, timing and real-image parity against Windows |
| Lower-face expressions | The configured tracker selected native packing and published 738 matched v1/v2 sequences at 49.8 Hz. Face presence passed on all 738 frames. The installed VRCFaceTracking module returned 2,602 updates with eight facial values matching the SDK. The tuned service published at 60.28 Hz with physical eye and face tracking active, averaging 6.60 ms from host capture to publication. | Verify individual gestures, tracking loss and reacquisition, and agreement with Windows on matched inputs. |
| User calibration | Native SDK launch guides headset height and lens spacing from live eye frames before the animated five-target collection. Fitting thresholds, validity flags and target order were checked against the Windows presenter. The Linux service supports manual collection, recovery and per-user profiles. The automatic presenter now implements the concurrent startup hint, success and failure displays, and dashboard cancellation. The SteamVR dashboard launches the presenter and reads combined gaze. | Verify the guides through the headset optics, calibrated gaze error, profile persistence and lifecycle on hardware. Complete outstanding transport and status comparisons. |
| Calibration persistence and device configuration | Opaque retrieve/apply/clear codecs, versioned identity/checksum archive, serial-bound startup restore before gaze, changed-ID retrieval with atomic save, optional Windows empty-profile handling, conditional post-stop restore, source-checked lens request, IPD conversion and opt-in OpenVR query | Validate live OpenVR query, firmware binding, IPD valid range, device acceptance and hardware behavior |
| Tracking state and quality | Partial validity and transport-freshness status | Actual module/device status and errors, user presence semantics, calibration improvement guidance, capabilities |
| Timing and capture synchronization | HTC metadata, source-checked mailbox and offset estimator, explicit clock queries, opt-in capability probe and native on-demand sample request; provisional timed wearable-to-output projection | Reference retry semantics, live probe behavior, timing and hardware clock verification, image association and complete stale-data policy |
| Runtime lifecycle | Native subset initialization/release; experimental explicitly configured launcher and synchronous session, timing and publication pump with acknowledged unsubscribe; opt-in facial retry and identity-constrained eye USB/HID read reconnect with calibration ownership tested on simulated disconnects | Physical USB/HID pairing and reconnect validation during calibration, facial identity and reconnect validation, real-device lifecycle and callbacks, power loss and teardown validation |
| Public output/API | Typed structures, frame handoff, eye-image API, lip preview, offline capture readout, live Python/JSON reader, synchronous callback registration and publication-driven hosted callbacks | Physical callback timing and overload behavior, remaining SDK behavior, image layout and physical live-output validation |
| VRCFaceTracking SRanipal bridge | The native SDK and Linux module delivered changing binocular gaze and jaw motion in the same IPC updates on hardware. Full desktop initialization and synthetic native OSC output passed with both SRanipal packages installed. | Verify physical gaze through desktop OSC, reconnect, invalid-value propagation and avatar delivery. Measure joint availability across a full run. |
| Diagnostics/configuration | Predictor status delivery for active legacy/v2 modules with independent source-checked timers and HID delivery counters; inspection and host-probe tools; opt-in same-user read-only eye and face snapshots; ordinary Q16 and advanced mode-based gaze frequency controls, per-tracker rate restoration, eye-selection controls and tracker-state query with original value/presence semantics | Remaining configuration controls, complete source lifecycle/error equivalence and physical validation |

Compatibility targets are anchored separately: original installer/runtime
1.3.1.1, bundled Tobii platform service 1.16.36.0, and the inspected consumer
SDK 1.3.2.0. Version differences must remain explicit. A full public API audit
still needs to identify any required functions absent from this matrix.

The export-name audit can be reproduced with `tools/audit_sdk_exports.py`
against a built `libSRanipal.so`; the current report is
`evidence/sdk-linux-export-audit.json`. Export presence alone does not prove
ABI or behavioral equivalence. All 25 names are present. The Linux calibration launch export requires a configured presenter. The native `CreateRuntimeConnection` client registers
on the discovered or explicitly configured loopback master port and retains the acknowledged
context. A native master receive timeout probes the configured alive port and distinguishes a responsive runtime from a lost connection. Linux hosts publish discoverable master and alive ports. Native clients can activate a configured systemd user service on demand. Both original Windows SDK builds completed registration and the Lip v2 module lifecycle against the Linux host under Wine. Both SDKs read all 27 Lip v1 and 60 Lip v2 weights, metadata and preview pixels from the same Linux facial inference run after warm-up on synthetic images. Both Windows builds polled camera-only Eye v2 data from the Linux eye pipeline using synthetic measurements. A concurrent frame replacement preserved the gaze sample’s sequence and timestamp. The SDK clients also changed gaze sensitivity and read the pupil-position calibration flag. Their ViveSR transport queried the legacy and v2 eye predictor field sizes before start and read the outputs after start. Both Windows builds registered Eye v2 camera-only callbacks, received a synthetic gaze frame, and unregistered. Their ViveSR callbacks received the full eye and lip predictor payloads for both versions. Both clients also polled and subscribed to the facial camera image, sequence and timestamp. Physical callback cadence, headset-selected prediction, device startup and live accuracy still require validation.

## First connected-host observations

The operator's first host preflight detected the separate 0bb4:0321 facial
tracker. Its 15-second capture reported 60 Hz, 14 consecutive frame-wait
timeouts, zero dequeued samples reaching the SDK, and zero damaged or short
frames. Facial inference therefore received no live image in this trial.
The verified HTC control HID opened for a passive two-second observation
and returned zero reports. The 2104:020f Tobii USB device was absent.
With the explicit facial stream switch, the next 15-second trial delivered
406 sampled v1/v2 sequence pairs, 401 observed pixel changes and zero frame
timeouts. Publication measured 27.44 Hz, with 36.18 ms mean processing time
and 474 missing driver frames. V2 jaw and all 37 named expression spans were
zero. The v1 aggregate span was 0.3663. That aggregate includes a slot which
can expose face-presence confidence while expressions are suppressed.
Live gaze, facial expression accuracy, camera packing and calibration remain open.
The [hardware test guide](first-hardware-test.md) includes a stream-switch
trial for the facial accessory and a single-request status trial for HTC HID.

## Latest implementation evidence

VRCFaceTracking can register with the standalone Rust eye producer before its
first measurement. In a cold-start replay the same module process first sent
unavailable values for all eight eye fields, then sent the first sample's gaze,
pupils and lid openness. The 0.1.6 bridge also matched all 51 assigned facial
outputs in module replay and delivered independent upper/lower lip funnel and
left/right mouth stretch over desktop OSC. The next physical checks are
cold startup, a held partial blink, and same-headset accuracy against the
Windows runtime. Cold-start evidence ·
Packaged bridge replay

The Python and Rust eye producers continue after a definite refusal to restore
a saved calibration, and recognize the tracker's explicit reply that calibration
is already inactive. Hardware accuracy following a successful restore still
requires paired fixation measurements. Startup calibration scenarios

The Linux calibration dashboard now shows failure when a target is rejected,
even if the Windows-compatible SDK exit code is zero. It opens evaluation
after a successful collection and compute. Both outcomes were exercised with
simulated Python and Rust camera sessions. [Calibration result handling](runtime-session-and-calibration.md)

In the HTC eye acquisition mode, both Linux implementations process each
callback batch before publishing its newest valid gaze sample. Stereo images
that arrive later in that same batch are available for the publication. The
effect on physical gaze and eyelid latency remains unmeasured.
[Eye callback and publication order](eye-image-pipeline.md)

During two simulated losses and reacquisitions of a face, the two Windows SDK
builds and the Linux SDK agreed on all 87 public weight slots across 185
frames to within 0.000001014. This compares the same generated input across
runtimes. Accuracy on a person's gestures still requires paired device
measurements. Facial SDK comparison

The legacy eye SDK and headset dashboard share the first-use and enable settings. The original x64 SDK gate was replayed for seven combinations of acceptance and enablement. On a private Monado runtime the actual Linux SDK launched its prompt, resumed after controller confirmation, read synthetic eye frame 77, and reopened the existing dashboard. With Japanese selected in the private Steam profile, both eyes of the SDK-spawned prompt matched the Japanese link rendered on the compositor. The foreground VR application kept focus through teardown. Physical controller pointing and headset readability remain open. Windows reference · Linux SDK and Monado trial

The desktop settings poll can stop the eye camera and legacy eye predictor while clients remain registered. Their handles and ownership survive the stop. The v2 predictor keeps its module state and facial tracking continues independently. The hosted launcher also supports the enabled-side power exchange with `--desktop-eye-power`. It checks the power result at camera startup and again before USB discovery. After startup, an enabled poll checks the final headset status and waits two seconds before the next settings read. Physical startup and power retention remain unverified in this mode. Windows settings-monitor replay · Power exchange reference

A one-minute host trial observed 7,196 eye sequences and 3,610 lower-face sequences. It recorded zero missing or superseded facial driver frames. Of 3,597 timed facial captures, one exceeded the camera interval. The module reported 11,273 unified updates, including 1,281 exact joint matches spanning 32.11 seconds from first match to last. Continuous binocular availability and angular accuracy remain unmeasured in this trial. Physical joint trial

The five-target accuracy trial uses the gaze ray recovered from the Windows dashboard for each SDK eye. A replay of the shipped managed code verifies the separate position and direction conversions, validity mask, and direction normalization. The nine-dot dashboard evaluation uses the projection and square hit areas recovered from the shipped scene. Physical target alignment, accuracy and the Windows comparison remain open. Gaze ray replay · Evaluation geometry · [Headset instructions](first-hardware-test.md#measuring-gaze-after-the-first-capture)

`eye_measurements.single_eye_from_wearable` independently translates HTC
`EyeCameraDevice.dll` VA7bc0..7dc0. All 48 output bytes match the original
instructions across 1,000 randomized per-eye inputs, including invalid flag
values and preservation of unrelated validity bits. The source uses exact
flag equality to 1; it copies measurement bits without adding scaling or
normalization. See `evidence/eye-measurement-conformance.json`.

This confirms the per-eye conversion boundary. The intervening 64-bit engine
numeric callback transformations and HTC callback layout are separately
source-checked and composed. The wearable-only trial verified live SDK delivery.
See `runtime-session-and-calibration.md` for current evidence and boundaries.
The trial did not measure angular accuracy or gaze-to-image timing.

The next live face trial found three of 385 model scores at or above 0.4
and zero frames past expression warm-up. None of 29 sampled previews reached
0.4 in either half order. The separate HTC keepalive trial received 115 valid
reports, sent 12 responses and observed Tobii USB enumeration. These establish
facial camera delivery and the eye wake exchange on one connected headset.
The jaw-motion trial now reports legacy expression change across slots 0–25.
Earlier aggregate measurements included slot 26 and cannot distinguish
expression motion from the presence score returned there during face absence.
The eye trial now selects the status-capable HID at the same USB port during
startup and verifies its descriptor on open. The configured facial trial
reads the camera's packing mode after applying the original sensor settings.
The supplied facial service now runs the reference sensor setup, mode query,
Start, Stop and Release sequence. Simulated disconnect and reopen of the same
camera verifies new packing selection through both SDK previews. The Windows
setup and release register reports match for both supported lengths.
Live wearable gaze, blinks and lower-face movement subsequently passed. The
configured facial trial and its limits are recorded in the physical facial
trial. A later headset trial
delivered changing stereo eye images and fractional eyelid values to
VRCFaceTracking. Its held half-open check did not pass. Camera and eyelid trial
