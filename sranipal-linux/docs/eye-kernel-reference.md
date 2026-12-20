# Eye-expression numerical reference: live readout remains unavailable

The eye-expression initializer and numerical postprocessor from the supplied
`EyePredictionModule.dll` can now be exercised in an isolated x86-64 emulator.
This is a development reference for the unfinished Linux translation, **not a
working eye-camera reader or a validated eye-tracking runtime**.

## Source and function boundaries

Original DLL SHA-256:
`3cb2946f09410441543b96e0d0c60cef413279d2781d8406d931c6bf06ff6d82`.
The initializer is VA `0x180010200`; the numerical postprocessor is
VA `0x18000f8a0` for v2 and VA `0x18000efb0` for v1. The v2 routine uses an 864-byte numerical state object. Internal numerical
helpers and STL vector copies are executed by Unicorn. Only private-memory
models for malloc, free, memmove and memset are supplied; every other imported
function is rejected. PE text is read/execute only, with instruction/time and
private-heap limits. No Windows loader, DllMain, clock, USB, filesystem or
network import executes, and no native vendor process is started.

The five raw model outputs fit this routine. Its lookup table at RVA `0x16770`
has separate rows: the first four pairs identify per-eye intermediate output
slots `(0,1),(2,3),(4,5),(6,7)`, while the next two identify raw input slots
`(1,2),(3,4)`. Those raw rows must not be interpreted as requiring ten model
outputs. Caller `Process` allocates/zeros30 intermediate floats and passes
constants0.2,0.5,0.5 set at VA `0x18000e2bf..0x18000e2e3`, plus two per-eye
origin-validity flags. The emulator requires those flags explicitly; they are
synthetic inputs in the current tests, not observed device validity.

The separate routine `0x18000e6e0` maintains a two-eye status history and
eventually calls `USBDevConnectDLL_SetEyeStatus`. `eye_status.EyeStatusHistory`
now implements the history and status calculation, with explicitly supplied
initial histories and index. `EyePipeline` can optionally record its processed
first two values into such an object after successful projection; an embedding
caller may evaluate the status separately. Recording and classification match
1,600 synthetic cases executed against isolated source instruction ranges; see
`evidence/eye-status-history-conformance.json`. The source uses a global ring
index, writes 16 slots but evaluates only slots 0–14, and classifies inputs
after binary32 rounding against double thresholds 0.4 and 0.6. This translation
does not send it to the headset.

The source allocation zeroes the status object's 0x1c8 bytes; the process
global ring index and initial last-success timestamp are zero. The code
evaluates after strictly more than one second has elapsed since the last
successful status call. On success it reads a fresh clock value for the next
baseline; on failure it retains the prior baseline, allowing another attempt
on the next frame. `EyeStatusHistory.fresh_process()` and
`EyeStatusScheduler` expose this policy without making any HID calls. An
embedding caller must supply monotonic nanoseconds, send the returned bit
through a separately validated transport, and explicitly report completion;
an unresolved attempt is never automatically retried. A 308-frame synthetic
trace with 70 attempted and 19 failed calls matched isolated original
instructions, including the one-second boundary; see
`evidence/eye-status-schedule-conformance.json`. The source USB library's
64-byte feature-report assembly now matches `build_tracking_status` for all
256 byte inputs with two stack-canary patterns each; both bundled copies have
identical assembly in this range. `EyeStatusScheduler.attempt_report` combines
the timer and report builder without sending anything. See
`evidence/tracking-status-report-conformance.json`. Device discovery, HID
send/error behavior, constructor helper side effects and the meaning of the
bit remain unverified. Full caller and runtime equivalence remains unverified.

The sender's instruction range `0x18000219a..0x1800021c6` checks for an
invalid handle and otherwise calls `HidD_SetFeature(handle, report, 64)`.
It does not test that call's return value before jumping to cleanup; the
function later returns `r15d`, initialized to zero on this path. An isolated
emulation checked valid and invalid handles and both feature-call return
values; both supplied DLLs have identical instructions in this range. See
`evidence/tracking-status-send-semantics.json`. This is not a whole-function
test: enumeration, cleanup side effects, other paths, and actual HID behavior
remain unverified. A future integration needs to distinguish the reference
function's reported result from actual Linux ioctl success.

## Evidence obtained

`evidence/eye-kernel-reference.json` records2,240 synthetic frames with all
four combinations of origin-validity flags, presence transitions and varying
model values. The outputs were finite and temporary allocations were released.
Hashes record each input/output/state trajectory. Five additional tests check
artifact identity, determinism, input rejection, allocation lifetimes and
rejection of an unmodeled Windows import.

The original reference report above is not independent translation conformance.
A subsequent independent Python initializer, main routine and frown translation
is now available in `src/sranipal_linux/eye_postprocess.py`. Its separate report,
`evidence/eye-postprocess-conformance.json`, compares all 30 outputs and all
864 state bytes against original instructions across 5,600 synthetic frames.
The translation itself executes no vendor instructions. Live image parity,
SDK projection, hardware behavior and calibrated gaze remain unverified.

Reproduce with the private DLL and optional oracle dependencies:

```sh
PYTHONPATH=src python3 tools/verify_eye_kernel.py \
  --dll /path/to/private/SourceDir/SRanipal/EyePredictionModule.dll \
  --output /path/to/new-eye-reference.json
```

## Additional consumer evidence for subsequent mapping work

The upstream SRanipalTrackingModule checkout includes a separate SDK
`ModuleLibs/SRanipal.dll`, file version **1.3.2.0**, SHA-256
`ad7cc9e96c00c7d5a04f1391358a1307d16dd4d4f6509e2b5364d3c5e63f7df7`.
This is not a DLL extracted from the1.3.1.1 MSI and must retain that distinction.
Its `GetEyeData_v2` at VA `0x180007e60` contains a Vive Pro Eye projection:
intermediate slots2/3 go to EyeData openness offsets0x34/0x64; slots4/5 to
wide0xd8/0xe4; slots6/7 to squeeze0xdc/0xe8; slots8/9 to frown0xe0/0xec.
The SDK sets its first byte from a comparison of slot0 with zero. These are
observed assignments, not a justification to invent gaze vectors or reinterpret
the field's presence semantics. No SDK mapping/IPC path was executed here.

## Actual readout status

`EyeStatusController` now composes the recovered scheduler and report builder
with an explicitly injected SetEyeStatus-level sender. Passing it as
`EyePipeline(status_controller=...)` shares its history with the expression
pipeline. Successful projection records the two eye values before evaluating
the send gate. A known nonzero result leaves the timer eligible for a later
frame; success samples a fresh completion clock. An exception or invalid result
leaves an unresolved attempt and blocks further frame inference until the
embedding caller explicitly reconciles it. The frame's accepted numerical
history is not rolled back after a send attempt. Tests exercise this with the
locally installed eye model and a simulated sender. The eye service now connects this policy to HTC HID with `--prediction-status`.
The installed eye systemd unit enables it. The bounded first acquisition trial
continues to use wake and keepalive alone. A standalone predictor sends the v2
status. In the hosted runtime a running camera-to-predictor link enables status
for that version, with independent timers for legacy and v2. Bypassed prediction
skips the update. The two original callers and timers matched a combined 616
synthetic frames. Legacy retains its process state across reconnect. Retiring
the last v2 predictor resets its object history and timer while preserving the
process ring index.

Each due status opens a separate handle to the HTC node selected at wake,
checks its VID/PID, serial, port when available and feature report 4 layout,
submits the recovered report and closes the handle. A selection failure
returns 1 to the scheduler. Once submitted, the reference sender returns 0
even for a failed feature transfer. The Linux diagnostics expose
`reports_sent` and `transfer_errors` independently of that return code.
The connected headset's USB descriptor confirms the 63-byte payload. The
physical effect of the predictor status report is still unmeasured.

No real eye images, calibrated gaze coordinates, pupil measurements or
end-to-end tracking accuracy/latency have been obtained. The host observed Tobii USB enumeration after HTC keepalive. Its first gaze trial then stopped on a tag-2 response. The corrected wire decoder has passed the Windows response comparisons. Live acquisition and calibrated gaze remain open. The headset's front multimedia camera is a different
device and does not establish access to its eye cameras.

## Frown and squeeze output mapping

The Process caller's zeroing loop (RVAs 0xe36b–0xe3a9) cleared all 30 floats
in an emulation with nonzero initial bytes and intact boundary canaries. A
write trace of the original numerical postprocessor across 5,600 frames and
all four gaze-origin validity combinations observed writes to slots 0–7.
The final routine writes slots 6/7, which the SDK projects to squeeze.
The SDK projects slots 8/9 to frown. Those slots retained their initial zeros
through every traced frame. This accounts for the constant frown values in
the five-image pipeline comparison. The trace covers the supplied module and
tested inputs. Physical facial movement and other runtime versions were not
part of this comparison.

## Legacy predictor and image getter

The default legacy `EyePredictionModule::Process` calls a separate numerical
routine at RVA 0xefb0. Its output has six binary32 slots (slot count set at
RVA 0x3205). Across the 5,600 synthetic frames in the numerical comparison,
these six floats matched the first six slots published by the Linux eye
pipeline, including the presence transitions and the four origin-validity
combinations. This verifies the shared computation for the tested input
histories. The v1 and v2 SDK modules can start at different times on Windows;
independent lifecycle histories still require comparison.

The isolated legacy publication block at RVAs 0x43c7–0x44af copied all six
floats, the 20,000 input pixel bytes, and both 32-bit metadata fields exactly.
The Linux legacy eye-image getter already uses this packed image and output
prefix. These checks cover numerical processing and field copies; physical
camera ordering remains unverified.

When legacy predictor Boolean parameter 0 is enabled, RVA 0x3f0c writes
zero, measured left openness and measured right openness to slots 0–2.
It preserves slots 3–5 and forwards pixels, sequence and timestamp.
The hosted Linux extension `SRanipalLinux_SetLegacyEyePredictionBypass`
sets that parameter on the initialized type-12 module. Legacy polling,
callbacks and the image getter use the six legacy slots. In particular,
the legacy polling SDK reads its two openness values from slots 2 and 3,
even in this mode. The service pauses the legacy numerical history during
bypass and continues processing v2. Clients of one Linux service share the
legacy mode. Removing the last legacy module clears it. The initial retained
slots are zero in Linux until the first normal prediction.

V2 has its own Boolean parameter 0 (setter RVA 0xe650). Its bypass branch
at RVA 0xe02c makes the same three assignments in a 30-float output.
`SRanipalLinux_SetEyePredictionBypass_v2` selects this mode on the hosted
type-14 module. The service retains slots 3–29 across bypassed frames and
pauses v2 numerical history and status updates. A normal legacy predictor
continues to receive model outputs. When both predictors bypass, the frame
still carries camera measurements and pixels and skips model inference.
The bypass setting is shared by clients of the same predictor version and
is cleared when its last module handle is retired.
