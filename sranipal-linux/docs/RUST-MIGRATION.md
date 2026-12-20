# Rust migration

Set `ASSETS` to your [local model directory](../MODELS.md) before running standalone commands.

Python remains the default implementation and a reference during migration.
Each Rust component must pass the relevant original-instruction comparisons,
Python trajectory comparisons and integration tests before replacing its
Python counterpart. Avoid changing model weights, normalization, validity
semantics or filtering while porting a component.

## Implemented first stage

`rust/crates/sranipal-core` contains safe Rust implementations of both lip
and both eye expression postprocessors, all eighteen gaze filters, measurement
record conversions, timestamp arithmetic, model operators, packed-image preprocessing
and owned graph/parameter loading and execution, with
explicit float32/float64 arithmetic and retained numerical
state. The project's core code forbids unsafe code. Its matrix products use
the safe API of pinned `ndarray` 0.17.2 with the Rust `matrixmultiply` backend;
neither BLAS linkage nor its optional threading feature is enabled. Transitive
implementation details are separate from the core's unsafe-code prohibition.
`rust/crates/sranipal-ffi` supplies a small C interface for the current runtime;
it now also links the local USB, HID and V4L2 driver crates. It validates lengths, alignment,
overlap and raw values, and commits state only after successful computation.
No input pointer is retained. The header is `rust/include/sranipal_numeric.h`.

The Python adapter preserves each postprocessor's state and output interface,
including rollback and the legacy private 28th slot. Both continuous lip
versions and independently owned hosted facial modules can select Rust.
Eye image processing, independently owned legacy/modern eye SDK modules and
the continuous legacy branch after bypass divergence can also select Rust.
The eye port retains all 864 state bytes, initializer write boundaries,
scalar expression filters, warmup/absence resets, adaptive baselines and the
original per-eye asymmetries. Its v1 branch skips the v2 frown stage.
Python orchestrates the default services. The standalone Rust facial producer handles
the facial camera, and the Rust eye replay processes recorded tracker events through
both SDK versions. The sections below describe native typed event decoding and
opt-in V4L2 camera capture.
USB/service byte framing and pending-request ownership can now run in Rust.
CPU image transforms, model loading and full graph execution can now run in Rust. The existing public SDK bridge remains C and the VRCFaceTracking
adapter remains managed code.

Build and run checks from the project:

```sh
cargo fetch --manifest-path rust/Cargo.toml --locked
cargo test --manifest-path rust/Cargo.toml --workspace --offline
cargo clippy --manifest-path rust/Cargo.toml --workspace --all-targets --offline -- -D warnings
cargo build --manifest-path rust/Cargo.toml --release --offline
```

To opt into Rust facial postprocessing on a later launch:

```sh
SRANIPAL_LINUX_LIP_NUMERICS=rust ./start-tracking --eye-images
```

To use Rust for both eye and facial expression postprocessing:

```sh
SRANIPAL_LINUX_EYE_NUMERICS=rust SRANIPAL_LINUX_LIP_NUMERICS=rust ./start-tracking --eye-images
```

These two selections affect expressions only. To also use Rust gaze smoothing
and its sensitivity/reset behavior:

```sh
SRANIPAL_LINUX_GAZE_NUMERICS=rust SRANIPAL_LINUX_EYE_NUMERICS=rust \
  SRANIPAL_LINUX_LIP_NUMERICS=rust ./start-tracking --eye-images
```

The combined launcher uses the Python eye service for acquisition. The
[standalone Rust wearable producer](#standalone-rust-wearable-eye-producer)
also supports gaze acquisition and reconnect.
Gaze smoothing can also be selected in wearable-only mode;
its initial output remains bypassed until the SDK sets sensitivity below one,
matching the source camera's behavior. The SDK sensitivity interface is unchanged.
Without `--eye-images`, wearable-only eye tracking does not run an expression model.

Measurement conversion and clock arithmetic have a separate opt-in. To select
all four implemented Rust components on a later launch:

```sh
SRANIPAL_LINUX_TRACKING_NUMERICS=rust SRANIPAL_LINUX_GAZE_NUMERICS=rust \
  SRANIPAL_LINUX_EYE_NUMERICS=rust SRANIPAL_LINUX_LIP_NUMERICS=rust \
  ./start-tracking --eye-images
```

The tracking selection covers service/engine/HTC/SDK record conversion, adjusted
device timestamps, low-32-bit callback milliseconds and the SDK's 20-bit clock
words/40-bit Linux clock representation. It does not move USB decoding, clock
sampling or the synchronization estimator into Rust. The live session, recorded
input and callback mailbox retain their backend selection; the command checks
the selected library before opening USB/HID. Diagnostics report
`tracking_numeric_backend`. The runtime host retains its selection for SDK clock
queries. Partial-field provenance and missing-value validity policy stay in
Python around the Rust converter.

To select Rust image preprocessing and model operators independently:

```sh
SRANIPAL_LINUX_INFERENCE=rust ./start-tracking --eye-images
```

This selection is independent of the four numerical postprocessing/conversion
settings above and can be combined with them. Each model keeps its selected
operators; each tracker keeps its preprocessing selection. The continuous and
dual-version trackers use the same paths, and the eye tracker still caches a
repeated image only while its graph, weights, evaluator and backend are unchanged.
Diagnostics report `inference_backend`. Python remains the default, with no
automatic fallback if an explicitly selected Rust library is missing or rejects
a frame. The Rust preprocessing path needs no OpenCV import.

Rust implements NCHW/OIHW valid convolution, max-pooling, dense multiplication,
separate float32 bias and ReLU, and the packed-image median5/split/cubic/normalize
transform. The median covers the packed seam; lip resizing preserves the original
float32 summation order and nearest-even saturation. C calls validate shapes,
lengths, finite inputs/results and workspace bounds before committing output.
Inputs may alias output, and caller buffers are never retained. Tensor/workspace
arrays are capped at 32M elements and matrix products at 2^31 scalar products.
With `SRANIPAL_LINUX_INFERENCE=rust`, the graph and parameters remain Python-owned.
With `SRANIPAL_LINUX_INFERENCE=rust-model`, the tracker instead uses Rust-owned
weights, graph execution, activation buffers, convolution scratch and packed-image
preprocessing. Both choices are experimental; Python remains the default.

```sh
SRANIPAL_LINUX_INFERENCE=rust-model ./start-tracking --eye-images
```

This changes the model component only; it can be combined with the four other
Rust selectors. It is not yet a standalone Rust tracking service. Missing symbols
or libraries fail during preflight, before opening devices. No silent fallback
is used. Do not switch a live session merely to run an offline comparison.

The native loader independently verifies both model SHA-256 hashes, then parses
the legacy little-endian parameter archive and typed JSON graph. It rejects
unknown/duplicate JSON fields, invalid graph edges/types/shapes/arity, unsupported
operators, archive bounds/headers/counts, nonfinite parameters and trailing bytes.
Only these two shipped model identities are accepted. Weights are immutable;
flatten nodes alias prior activations. Image scratch and model/convolution buffers
are reused. Matrixmultiply may still allocate temporary internal packing buffers.

The C interface uses monotonic integer handles, serialized per-model calls and
explicit close. Closing rejects future handle lookups; a call already holding
the model may finish. No caller pointer is retained. Output commits only after a
successful run; invalid/nonfinite inputs leave caller output unchanged, and a
later valid frame can recover. A caught panic poisons that handle. The Python
`RustModel` adapter supplies explicit close/context-manager support and a finalizer.
Native eye-image caching is invalidated by a changed or closed model.

For an offline run without Python, OpenCV, TVM or original executable libraries:

```sh
rust/target/release/sranipal-model --model eye \
  --graph "$ASSETS"/model/EyePrediction/00-0000.params_opencl.json \
  --params "$ASSETS"/model/EyePrediction/00-0000.params_opencl.params \
  --synthetic zeros
```

Use `--image FILE` for exactly 20,000 eye or 320,000 facial grayscale bytes, or
`--input FILE` for exactly 20,000 little-endian float32 tensor elements. Exactly
one input mode is required. Output is JSON with raw model outputs and resource
counters, not SDK frames or gaze estimates.

For debugging, direct `LegacyModel(...)` construction deliberately retains its
Python graph/parameter inspection interface. Under `rust-model` it uses the Rust
operator bridge and reports `rust`; tracker construction through
`load_inference_model` selects the fully owned native model. Native models do not
expose mutable `.params` or per-node trace APIs.

Typed JSON parsing follows the [Serde derive documentation](https://serde.rs/derive.html)
and [serde_json from_slice API](https://docs.rs/serde_json/1.0.154/serde_json/fn.from_slice.html).
SHA-256 uses the [RustCrypto sha2 API](https://docs.rs/sha2/0.10.9/sha2/).

The matrix multiplication API and backend choice follow the
[ndarray 0.17.2 documentation](https://docs.rs/ndarray/0.17.2/ndarray/linalg/fn.general_mat_mul.html).
Cargo.lock pins all transitive dependencies. The first fetch requires network
access; subsequent build/test commands can run offline from the Cargo cache.

This inference backend is still experimental. The measured build is slower
than the existing NumPy/OpenBLAS pipeline; its live cadence/performance gate is
open. Keep Python inference for regular tracking while the port and optimization
continue. This does not affect the separately selectable Rust postprocessors.

The ordinary command continues to select Python. A relocated or packaged
library can be selected through the absolute `SRANIPAL_LINUX_RUST_LIBRARY`
path. An invalid selection or missing Rust library is an error; it never
silently changes backends. Build outputs are ignored by Git, while Rust source,
Cargo manifests/lockfile, adapter and evidence are committed.

Rust numerical comparison
records 9,080 synthetic frames across both lip versions. It compares every
visible output and original numeric state byte with the supplied DLL's isolated
instructions, as well as complete Python state and private output storage.
This does not establish complete application parity or measured headset latency.
The first lip migration passed the complete 1,185-test suite and a separate 85-test run with Rust selected;
see migration validation.

Eye numerical comparison
compares 14,400 frames across both original eye expression versions, all four
origin-validity combinations, changing flags, absence/reacquisition, threshold
boundaries and signed counter wrap. Every exposed output and all 864 state bytes
match both Python and isolated original instructions. Four initializer canary
patterns additionally match the original's untouched fields. The integration
checks exercise SDK projection, independent module histories, lifecycle resets,
bypass divergence, rejected C arguments and rollback after failed projection.
See eye migration validation.
The full regression suite passed 1,193 tests without skips. A separate run with
both Rust backends selected passed 219 tests and skipped one private-model test
whose relative asset path was absent; that test then passed with the explicit
asset directory. Six Rust unit tests and Clippy also pass. These are offline
comparisons, not a new live headset trial.

Gaze comparison records 3,400
complete SDK gaze records and 61,200 scalar updates against the original camera
instructions. Outputs and every defined filter state field match. It covers
repeated clock ticks, same-value resets, retained histories during bypass,
quiet-NaN sensitivity payloads, boundary values and two camera instances sharing
one getter while retaining independent histories. The migration C ABI stores
the original bank order (combined direction before origin); the adapter maps
this to the Python history interface's origin-before-direction order. The
assembly evidence documents that
permutation and the camera caller's conditional output copy.

Both continuous and hosted cameras can select this backend. Invalid selection
or a missing library fails before opening USB or creating hosted modules.
The Python adapter retains existing scalar state objects for checkpoint/rollback
compatibility and sends one complete bank through the C ABI per sample; a
standalone Rust owner will remove that serialization. See
gaze migration validation.
The full suite passed 1,201 tests, and a separate 257-test integration run with
all three Rust numerical backends selected passed without skips. Nine Rust
unit tests, formatting and Clippy checks also pass.
No live clock-mapping or performance claim follows from this numerical port.

Measurement/clock comparison
records 9,009 cases against the supplied stream-engine, camera and SDK instructions
with Rust selected. It checks service-to-engine flags, enum remapping, HTC callback
expansion, per-eye and full SDK records, timestamp adjustment and clock encoding.
All output bytes match, including retained padding and unused improvement slots.
The oracle also runs an existing original performance-counter scaling check;
that separate helper was not ported and is excluded from the 9,009 count.

The combined service-to-HTC-to-SDK conversion crosses the migration ABI once,
using a zeroed intermediate engine buffer and independently retained HTC/SDK
destinations. Boundary tests check invalid counts before mutation, null/length
errors, unaligned and overlapping buffers, signed offset extremes, rollover,
duplicate fields, partial provenance and the Python clock's unbounded integer
contract. Integration tests keep backend selection stable through environment
changes and verify startup rejection before opening devices. See
tracking migration validation
for the recorded regression results: 1,209 tests in the full suite and 381
integration tests with all four Rust components selected, without failures or
skips. Eleven Rust unit tests, formatting and Clippy checks also pass.
These comparisons do not establish physical
clock alignment, calibration accuracy or an end-to-end performance improvement.

Rust inference conformance checks
all 280,000 preprocessing float bit patterns across fourteen synthetic images
against both the source-derived reference and the installer OpenCV DLL in a
temporary Wine prefix. Ninety-eight numerical layer comparisons and fourteen
complete model comparisons pass against Python at 1e-4 absolute/relative
tolerance. Six convolution layers and four full-model inputs additionally pass
against the hash-verified original kernel sources compiled into temporary CPU
oracles. A 320-frame eye sequence reaches the original postprocessor/SDK fields
within 7.16e-7 maximum absolute error. A 384-frame facial sequence, including
both packing modes, matches all 27 legacy and 60 modern weights within 2.63e-6.
These are synthetic sequences, not optical accuracy or live cadence tests.

The full regression suite passed 1,218 tests, and 430 integration tests passed
with all five Rust backend selections enabled, with no skips. Fourteen Rust unit
tests, formatting and Clippy checks pass. The C boundary tests cover nulls,
lengths, alignment, aliasing, oversized shapes, nonfinite inputs/overflow and
unchanged output after rejection. Integration also exercises model/parameter
replacement, input strides, retained selection, cache hits and startup failure
before opening a device. See validation.

The isolated timing run uses a
fresh process for each model/backend, six warmups and sixty measured synthetic
images. This avoids attributing previous NumPy/BLAS worker spin time to Rust,
which can happen in the alternating same-process measurements also retained in
the conformance report. Under the observed host load:

| Preprocessing + inference | Python median / p95 | Rust median / p95 |
|---|---|---|
| Eye | 9.33 / 12.16 ms | 18.45 / 25.06 ms |
| Facial | 10.20 / 13.96 ms | 23.47 / 31.13 ms |

Python used two BLAS threads; Rust used its single-threaded CPU operators.
The report includes process CPU time and load averages. These measurements
exclude loading, capture, postprocessing and SDK publication. They demonstrate
an unresolved performance gap, not a Rust speedup or sustained headset rate.
Reproduce with `tools/measure_rust_inference.py --assets "$ASSETS"
--output /tmp/rust-inference-timing.json` using the project Python environment.

## Owned Rust model validation

Owned model comparisons cover 14 packed
image cases against Python, with maximum raw-output error 3.576279e-7. The native
packed-image and preprocessed-tensor paths agree bit for bit. Four direct native
full-model tensor runs agree with original model kernels (maximum 4.768372e-7).
The real native tracker integration also passed 320 synthetic eye frames against
the original eye postprocessor/SDK mapping (maximum 7.152557e-7) and 384 facial
frames through both legacy and modern original postprocessors (maximum
2.622605e-6). These retain the original comparison tolerance of 1e-4 absolute
and relative; they do not establish live optical accuracy or GPU-driver behavior.

Migration validation records
native ownership, stale handles, aliasing, invalid input, overflow recovery,
concurrent calls, standalone CLI and tracker-cache tests, plus broader regressions.
All 1,226 default-suite tests, 434 tests with Rust models and all four Rust
numerical selectors, and 17 Rust unit tests passed. The Python graph-mutation/cache
tests remain in the default suite; native models have their own immutable-model/cache
tests. A supplemental direct-C concurrency check also passed.

Fresh-process timing compares
Python, the Rust operator bridge and the Rust-owned model. Rust ownership avoids
repeated weight validation and application buffer allocation, but this is still
an experimental CPU path. Measurements exclude acquisition, postprocessing,
SDK publication and model loading; the Python backend uses two BLAS threads,
while Rust uses one thread. In the final local run, median preprocessing plus
model time was 13.31 ms eye / 18.20 ms facial for Rust-owned execution, compared
with 21.58 / 28.23 ms for the Rust operator bridge and 12.15 / 13.73 ms for Python.
Host load varies; these figures do not justify switching the default. No Rust
live-headset performance claim is established.

## Rust service framing and request ownership

`SRANIPAL_LINUX_WIRE=rust` selects Rust-owned inner-service framing, both explicit
experimental USB length profiles, platform-channel reassembly, outgoing USB
fragmentation, header/prefix serialization and pending-request bookkeeping.
It also selects typed eye-event decoding, source record projection, image
sampling and control command/reply codecs, described below.
Python remains the default. This choice is independent of model and numeric
selectors; the link and broker retain their selected backend.

```sh
SRANIPAL_LINUX_WIRE=rust ./start-tracking --eye-images
```

The host resolves the packaged Rust library path once. It checks explicit
library overrides on each lookup. In seven paired offline measurements, this
reduced median public decoder time from 331 to 24 µs for a 64-byte HID status
report and from 367 to 53 µs for a 33-field wearable report. Both outputs
matched the Python reference. Headset-to-avatar latency requires a separate
measurement. Decoder measurements and inputs.

The command preflights required symbols before opening USB/HID, including in
wearable-only mode. Diagnostics report `wire_backend`. The new component does
not open devices, negotiate authorization, change subscriptions or retry
requests. Those operations remain with their existing owners. Separate Rust components now implement USB/HID/V4L2 I/O and clock sampling.
The Python launcher can delegate individual calibration transactions to Rust.
The separate native wearable producer owns acquisition and device calibration
when `sranipal-host --live` starts it. The bundled target presenter uses Python.

Platform input handles the incoming channel bitmask and total envelope length,
feeds selected-channel body bytes incrementally into the inner parser, and can
emit complete gaze messages before the rest of an image envelope arrives.
The packet retains the mask of the envelope that completes it. Unselected-channel
bytes do not disturb partial inner messages. Outgoing fragments keep the source
4087-byte limit and shorten exact multiples of 512 by one byte.

Malformed feeds discard partial framing state and expose no messages from that
failed public feed call. `finish` reports truncation while preserving state for
more input; `reset` clears it. Rust retains at most one partial message/envelope.
The migration ABI bounds each input call to 1 MiB and uses a reusable 3 MiB
output buffer; the adapter splits larger public feeds and preserves their order
and error behavior. Returned Python messages own their payload bytes.

Rust owns pending identities, opcodes, generations and deadlines. IDs never
repeat, even after disconnect. Late, duplicate, mismatched or expired replies
cannot complete a new request. A builder/validation failure leaves its candidate
ID available. Cancellation/expiry retires local bookkeeping only. These deadline
rules preserve the existing Linux host policy; original Windows deadline/callback
timing is still a separate parity gate. Both backends now reject nonfinite host
clock samples before changing pending state, and reply IDs are checked before
crossing the uint32 C boundary. Closing the link releases both native handles and
closes its transport even if state cleanup raises.

The pure Rust offline command replays a regular capture file without Python:

```sh
rust/target/release/sranipal-wire --profile platform --channel 0 \
  --input /absolute/path/to/capture.bin --chunk-size 16384 --details on
```

Other profiles are `service`, `total`, and `excludes-prefix`; channel is required
only for `platform`. It outputs message metadata and payload hashes, then a
summary. An incomplete or malformed stream exits nonzero. It does not write to
or claim a headset. This is a transport replay tool, not a complete Rust tracker.
The handle/buffer/status ABI is documented in `rust/include/sranipal_wire.h`.

Wire conformance compares 300 encoded
messages, 300 fragment batches, 3,800 feed results, 3,800 truncation/finish checks
and 4,000 broker actions against Python. Original service instruction comparisons
cover 500 fragmented inner messages, 806 startup/subscription commands, and 549
outgoing USB fragments. Incremental input dispatch matches at five read sizes,
including gaze arriving before the image envelope completes. That verifier
covers headers, prefixes and USB fragments; command payload verification is
recorded in the control stage below. Endpoint I/O, OS locks and channel callbacks are
stubbed in the original comparison. The input queue checks verify existing queue
constants/behavior, not a new Rust device driver.

Wire migration validation
records 1,238 passing default-suite tests, 1,234 passing tests with all Rust
selectors enabled, and 22 passing Rust unit tests. Four legacy mutable-model
cache tests run only in the default suite; native cache tests run in both.
Validation includes invalid/stale handle checks, buffer bounds, aliasing,
cleanup failures, full-capacity request retirement, standalone replay and the
unresolved physical-device gates. No Rust live-headset throughput or reconnect
claim follows from these offline results.

## Rust typed eye events and image sampling

The safe Rust `payload` module decodes wearable `0x505`, foveated `0x509` and
image `0x508`/`0x50b` payloads. It preserves ordered duplicate fields, image-list
metadata and source fixed-point rounding. Unknown typed containers are skipped
within the same 64-level bound. Complete payloads are limited to 256 fields and
64 KiB wearable/foveated or 256 KiB image data; truncation and trailing bytes fail.
These wire bounds do not impose a new 256-field cap on manually constructed
projection inputs.

Rust also builds the 208/56-byte intermediate records and 252/52-byte callbacks,
including implicit field-presence flags, invalid-enum retention and untouched
initial bytes. Image projection owns the blob separately from its 0x5a8-byte
record, keeps the pointer slot zero, and preserves trailing entries after a
shorter duplicate region/LED list. The decoder accepts up to 64 list items;
collection projection retains the original ten-region and 64-LED limits.

The first-region converter checks the complete required field profile, 8-bit
200×200 geometry, stride, offset and buffer extent before sampling even rows
and columns into 10,000 pixels. Source frame/time and eye identity remain
explicit. This stage does not change image pairing, arrival expiry, field
provenance masks or clock synchronization policy.

The existing `SRANIPAL_LINUX_WIRE=rust` selector enables this work; no extra
selector is needed. `EyeSession` fixes its payload backend from its link at
construction and passes it through decoding and projection independently of
the measurement numeric backend. Preflight requires the new symbol before
device access. Python retains public dataclasses at the migration boundary;
a complete native runtime can use the Rust field types directly.

`rust/include/sranipal_payload.h` documents the stateless C API and canonical
field representation. It retains no pointers and does not mutate output or
its returned length on failure. Input/output aliasing is supported. Invalid
sizes, overflow, list geometry and overlapping output/length pointers are
checked. The Python bridge reuses a thread-local output buffer.

Payload conformance compares
1,200 events and intermediate records, 2,800 callback records, 400 complete
image projections, 400 direct sampling cases and 6,000 mutated events with
Python. Isolated original service comparisons cover 100 wearable events,
100 foveated events, 1,000 foveated callback records, 100 image events,
100 sampling cases and 200 nested unknown-field cases. The associated
1,000 sequence-gate comparisons still exercise the Python pairing policy;
they do not establish a Rust pairing implementation. Both backends also
match all 252 bytes from the original wearable callback across 13 floating-point
edge cases on each of the four normalized axes, including signed zero,
infinities and signaling NaNs. Original callback replay

Payload migration validation
records 1,247 passing default tests, 1,243 passing tests with all Rust backends
selected, and 28 passing Rust unit tests, including boundary checks. Four
LegacyModel mutable-cache tests run only in the default suite; native model
cache tests run in both. These are offline results. Rust live-device throughput,
optical accuracy, hardware lifecycle and complete feature parity remain open.
Python stays the default, and this change does not replace running processes
or installed VRCFaceTracking modules.

## Rust control command and reply codecs

The safe Rust `control` module now builds the existing Tobii subscription,
frequency, enabled-eye, calibration, lens-configuration and startup command
bodies. It also decodes protocol negotiation, unit information, PPU state,
calibration results/blobs, tracker text records, frequency responses and
notifications, and stream/column catalogues. Numeric helpers cover HTC point
and IPD conversion plus source tracker integer parsing and value/presence records.

Q16/Q42 commands round through float32 before scaling, reject unrepresentable
or nonfinite values, and retain source byte order. Replies preserve raw per-eye
result codes, consume frequency elements beyond the ten retained values, keep
source C-string truncation/NUL rules and enforce the reference decoder arenas.
The platform service can use the Rust calibration transaction owner to correlate
nonzero statuses with the original request. It preserves an empty profile read
as a result. Saving or applying a profile requires a nonempty blob.

Rust computes the original PPU and camera HMAC-MD5 exchanges, including the
source's exact keys/trailer, empty-challenge rules and echoed feature/slot.
The separate ReVision profile retains its fixed feature/slot and nonempty
challenge requirement. This implements the existing authorization exchange;
it does not skip a device challenge or claim authorization on rejection.
The implementation pins RustCrypto [md-5 0.10.6](https://docs.rs/md-5/0.10.6/md5/)
and [hmac 0.12.1](https://docs.rs/hmac/0.12.1/hmac/); Cargo.lock also pins the
new transitive `subtle` dependency. These implement the reference protocol's
hash algorithm, not a new security design.

`SRANIPAL_LINUX_WIRE=rust` selects the codecs. `EyeSession` and
`CalibrationSession` retain their backend even if the environment later changes.
The request broker fixes the same selection for direct requests. Identity-only
builder callbacks use a scoped `ContextVar`; nested calls restore
it on exceptions and do not change other threads' selection. The symbol is
preflighted before device access. `rust/include/sranipal_control.h` documents
the stateless C boundary, canonical arguments, bounds and error codes. Errors
leave output bytes and length untouched; caller input/output aliasing is supported.

Control conformance records 6,220
command, 4,600 reply, 600 authorization, 420 numeric, 200 state-record and 5,000
malformed-input comparisons against Python. Ten reference verifiers compare
isolated original calibration builders/readers, subscriptions, property and
catalogue readers, tracker state, PPU/camera authorization, IPD conversion and
HTC target conversion. Their transport/OS/callback boundaries are stubbed;
all comparisons are offline.

Control migration validation
records 1,257 passing default tests, 1,253 passing tests with all Rust backends
selected, and 34 passing Rust unit tests. Four mutable LegacyModel cache tests
run only in the default suite; native model cache tests run in both. The simulated
SDK-launched calibration fixture injects its fake display explicitly, allowing
the real Rust library to load without opening a physical display. The results
in that report cover the command and reply codecs. The later calibration
comparison below exercises the transaction lifecycle and SDK result propagation.

## Rust stereo image ownership

The safe `images` module owns up to two pending 10,000-byte sampled eye images.
It implements the original wrapping sequence gate, same-eye replacement and
pair emission in eye-ID order. It preserves both source frame numbers and
timestamps, including pairs with different frame numbers. Reset clears images
and sequence history while retaining freshness configuration and expiry counts.

Optional arrival expiry matches the current Linux policy: a pending eye expires
when its age exceeds the configured maximum, or the supplied clock moves
backward. Equality at the age boundary remains valid. The clock is supplied by
the host; Rust does not read a system clock or infer device synchronization.
This policy is not evidence for a Windows timeout. Invalid images, nonfinite
clocks and invalid configuration leave the state unchanged. Manually supplied
source timestamps now require a non-boolean unsigned 64-bit integer in both
backends, matching the decoded wire field.

`SRANIPAL_LINUX_WIRE=rust` selects this owner as well. `EyeSession` fixes the
assembler selection from its link. Python keeps the public image/pair dataclasses
and supplies the arrival clock; it does not retain pending image buffers or
execute the pairing policy in Rust mode. Diagnostic properties copy native
snapshots. Final image concatenation into the NumPy model input remains Python.

`rust/include/sranipal_images.h` documents the additive C interface. Handles
are serialized, never reused, and retired explicitly or by the Python finalizer.
A call already holding native state can finish after close. Output and length
buffers remain unchanged on error; a too-small output does not consume an image.
Input/output aliasing is supported, while the separate length pointer must not
overlap either buffer. The entire native state owns its bytes and retains no
caller pointers. Preflight checks all new symbols before device access.

Image conformance covers 10,000
sequence-gate comparisons and 12,000 stateful operations with complete state
comparisons against Python: 1,469 emitted pairs, 3,460 expired images, 509 resets
and 472 configuration attempts. The original isolated instructions independently
match 1,000 Rust sequence-gate cases and 100 pixel-sampling cases. That original
oracle does not execute the complete image callback/owner; full owner comparisons
use the current Python implementation. No physical device commands are sent.

Image migration validation
records the full default and Rust-selected regression suites, native unit tests,
FFI failure/aliasing checks, independent-stream ownership, concurrent close and
finalizer checks. Live Rust throughput and physical lifecycle remain unverified.

## Rust clock synchronization state

The safe `time_sync` module owns the ten accepted samples, last completed sample,
selected sample and host/device offset. Its integer estimator accepts delays up
to 6,000 microseconds and compares age-weighted delays over a 30-second candidate
window when a new sample is accepted. Ties keep the newer selection. Older
history is retained until the ten-entry ring evicts it; this is not a timer that
automatically clears the offset. The eye service can separately select Rust to enforce its maximum clock age.

An exchange slower than 6,000 microseconds updates the last sample while retaining
the accepted history and offset. A timeout supplies no new sample. Monotonicity
is checked against the latest accepted sample, including the case where the last
slow exchange has a later timestamp. Invalid values leave all state unchanged.
Internal sample identities preserve the Python service's distinction between a
completed exchange and a timeout, even when two completed samples have identical
timestamp values. The adapter caches only current immutable sample views and
does not implement sample selection or maintain independent history.

`SRANIPAL_LINUX_WIRE=rust` selects the estimator and USB clock codecs.
`EyeSession` fixes its estimator backend from the link. `LinuxEyeUsb` fixes its
codec backend before opening a device and preflights all native symbols. Rust
builds ctrl1/legacy USB setup fields and the legacy query payload, and decodes
the two clock response formats. The USB backend selects the transfer owner.
The eye clock backend selects the scheduling policy described below.

`rust/include/sranipal_time_sync.h` documents native handles, bounded snapshots,
sample identities and error semantics. Output-capacity and validation failures
leave state, output and returned length unchanged. Input/output aliasing is
supported, and overlapping length storage is rejected. Explicit replay-offset
injection preserves the existing recorded-data/test interface; it is distinct
from a device synchronization sample and does not create accepted history.
Reset clears samples and offset while retaining only the internal identity
counter. Handles are retired explicitly or by the adapter's finalizer.

Clock conformance records 12,000
state operations and full-state comparisons with Python, including 7,333 accepted
samples, 2,065 slow samples, 2,009 invalid samples, 357 resets and 236 replay-offset
updates. Another 4,169 comparisons cover clock request/reply codecs and invalid
inputs. The original engine independently matches Rust acceptance and offsets
for 2,004 exchanges. Original service comparisons cover 200 ctrl1 and 1,000
legacy successful replies plus three transport-failure cases with OS/USB calls
stubbed. Those failure observations do not prove a native USB driver.

Clock migration validation
records default/Rust-selected regression suites, native tests and checks for
timeout recovery, slow-exchange completion, stable sample identity, ring/age
boundaries, FFI failure atomicity, aliasing, finalization and preflight-before-open.
No live hardware throughput, clock accuracy or optical accuracy claim follows
from these offline results. Python remains the default.

## Rust USB identity and startup state

The safe `usb` module parses the bounded 24–512-byte device-information response,
validates the known platform/firmware identity, builds metadata and channel setup
records, checks the 18-byte USB descriptor and decodes Linux connection topology.
The platform profile selects only known property names, ignores unrecognized
records and preserves text following the first equals sign. The ReVision profile
retains strict ASCII/line rules and its additional server-build check. Both keep
the existing rejection of conflicting required properties. Declared payload
length bounds parsing; bytes beyond that length are not interpreted as properties.

Rust also owns metadata-query, clock-probe and twelve-channel startup state.
Beginning a submitted operation makes its outcome uncertain until completion.
An uncertain query or probe cannot be repeated on the same owner, and an
uncertain channel is never selected as unused. Channel completion must match
the opening/closing operation. These are the existing Linux transport policies,
with explicit direction checks, not a claim to reproduce the entire Windows
startup worker. High-level protocol authorization and session state remain Python.

`SRANIPAL_LINUX_WIRE=rust` enables these components. The existing `LinuxEyeUsb`
transport pins the backend at construction, checks native symbols before open,
and delegates records and startup transitions to Rust. Python retains the actual
open/claim/ioctl/poll operations, asynchronous URB buffers, deadline handling,
unsupported-clock fallback policy and fd cleanup. Native state is released on
failed acquisition and normal close; queued storage remains alive until fd close.
No new device operation or implicit retry is introduced.

`rust/include/sranipal_usb.h` documents the codecs and state interface. Startup
handles use the existing native wire registry with a distinct kind, which checks
wrong-kind and closed handles. Calls on a handle serialize. Capacity, validation
and transition errors preserve native state, output and length; codecs support
input/output aliasing and reject overlapping length storage. Descriptor/topology
decoding alone does not prove the identity of an opened device: file-type, kernel
major and expected physical-port checks remain in the transport.

USB startup conformance records
8,010 metadata comparisons, 12,000 mutated metadata comparisons, 4,000 identity
records, 37 setup cases and 15,200 startup operations with Python. Original
instructions independently match seven metadata cases, four firmware-gate cases
and the metadata OUT/IN setup and payload. USB and logging calls are stubbed;
malformed-input restrictions are the Linux bounded-parser policy.

USB startup migration validation
records default/Rust-selected regression suites, Rust tests, unchanged synthetic
transport ordering and failure recovery, codec bounds, native handle cleanup,
backend retention and preflight before device open. This stage does not implement
native kernel transfer ownership or establish live Rust acquisition throughput.

## Rust usbfs transport ownership

`sranipal-usb` now implements the actual Linux x86-64 USB operations: opening an
explicit device node, descriptor and optional physical-port checks, interface-0
claim/release, control and bulk transfers, clock acquisition, channel startup,
and a four-request 16 KiB input queue. This crate isolates the required unsafe
kernel boundary from `sranipal-core`, which continues to forbid unsafe code.
The existing metadata, clock and startup codecs are reused. No driver detach,
device reset, firmware operation, discovery or HID operation is added.

`SRANIPAL_LINUX_USB=rust` selects this owner through the existing `LinuxEyeUsb`
factory; the default remains `python`. This selection is independent of
`SRANIPAL_LINUX_WIRE` and every numerical selector. Preflight checks the I/O ABI
and symbols before tracking startup. Importing or checking the library never
opens a device. The Python adapter retains the public read/write, clock, metadata,
channel and queue-statistics methods. Native owners are opaque rather than
exposing a Python file descriptor. Native deadlines require `time.monotonic`;
custom injected clocks are supported by the Rust test kernel, not the live adapter.

Each owner retains its fd, startup state, queued URBs and buffers. Four requests
are submitted before the first platform channel-open control. Completions may
arrive out of order but publication follows submission order. A bounded read
retains the remainder for the next call, and an empty completed transfer remains
distinct from a timeout. Replenishment occurs only after the corresponding URB
has been reaped and its bytes copied. The final channel close cancels and reaps
the queue; failure or deadline expiry closes the fd before freeing storage.
Partial priming, invalid completion addresses, failed replenishment and unplug
also retire the fd before queue storage. Close is idempotent and does not retry
Linux `close` after `EINTR`. The ownership assumptions were checked against
[Linux usbfs release and async cleanup](https://github.com/torvalds/linux/blob/master/drivers/usb/core/devio.c).

Metadata OUT and channel operations retain the previous one-attempt policy.
Uncertain OUT errors are not reclassified as reconnectable input disconnects.
Only known unsupported ctrl1 errors select the legacy clock method; other probe
failures remain failures. Legacy clock expiry before submission has a different
error from expiry after sending the request. Interrupted synchronous IN retries
recalculate the original deadline; OUT is never automatically replayed.

`rust/include/sranipal_usb_io.h` documents the C interface. Registry handles are
never reused; operations serialize on each owner, and close waits for an active
call. Input/output bounds and capacities are checked before I/O. Caller pointers
are never retained. Driver-owned allocations are retained while usbfs owns them.
The Python adapter preserves the existing timeout, partial-write, node-access and
disconnect exception categories. It converts validated metadata to the existing
dictionary API in Python; authorization/session orchestration also remains Python.

USB I/O validation records
the fake-kernel driver tests, C-header layout comparison, ABI argument bounds,
adapter selection/preflight/error forwarding and the default/Rust-selected
regression suites. The latter select the six numerical/protocol Rust backends
while leaving USB I/O explicitly Python for the existing synthetic syscall
fixtures. They are **not** a live Rust acquisition test. The new driver is tested
through its injected Rust kernel, and the Python adapter through a simulated C
boundary. Hardware throughput, sustained latency, physical startup/shutdown and
reconnect with this driver remain unverified. The working launcher and installed
VRCFaceTracking modules have not been switched to Rust.

## Rust HTC HID reports and hidraw transport

`sranipal-core::hid` implements HTC status decoding, incremental IEEE CRC-32
over serial/nonce bytes, keepalive payload packing, the initial status request
and all uint8 predictor-status inputs. It also parses bounded HID descriptors:
application usages, global push/pop, feature report lengths and collection
ownership. The predictor report check requires 504 payload bits for report 4
under the HTC status collection and verifies that command bits are not constant
padding. Input/output report fields do not contribute to feature offsets.
Long items remain permitted for usage discovery but rejected for feature-layout
validation, matching Python. Native descriptors are bounded to Linux's 4096-byte
limit; malformed and overflowing field totals cannot pass the tracking-feature check.

`SRANIPAL_LINUX_WIRE=rust` selects these offline codecs. The separate
`SRANIPAL_LINUX_HID=rust` setting selects actual `sranipal-hid` I/O through the
existing `LinuxHid` factory. Its default is `python`, independent of USB I/O and
numerical selection. Import and symbol preflight perform no device operations.
The driver opens only an explicit `/dev/hidrawN`, checks the opened character
device and USB HTC 0bb4:0309 identity, then supports descriptor checks, printable
ASCII serial reads, physical-port checks, deadline-based input and bounded
feature writes. Port validation uses the opened device's major/minor and its
nearest USB ancestor, rather than trusting the node number from discovery.
Native sysfs roots must be UTF-8 paths; vendor/product text reads are bounded.

The syscall boundary checks every supported ioctl's buffer length before calling
libc. No caller buffers are retained. [Linux hidraw documentation](https://www.kernel.org/doc/html/latest/hid/hidraw.html)
and the installed C headers supply the Linux ABI, not the Windows reference.
Reads use `ppoll` and recalculate the original monotonic deadline after EINTR or
EAGAIN. EOF and input-side device removal retain the existing `HidDisconnected`
classification. Feature writes are one attempt; short results and syscall
failures remain generic I/O failures with uncertain delivery. Opening read-only
never permits a feature write. There is no reset, detach, firmware operation or
implicit report transmission during construction.

`rust/include/sranipal_hid.h` documents the offline and live C interfaces. Each
opaque owner serializes operations. Close waits for an active operation and
retires the handle even if Linux close returns an error; close is not retried.
The existing Python keepalive worker can use this driver and retains its explicit
start, readiness, stop and owned/borrowed-transport policy. A stuck feature ioctl
still owns the handle: a worker stop timeout must not close it underneath the
kernel call. The new adapter integration test checks this boundary. Keepalive
threading and counters are added in the next stage below. Enumeration and the
predictor's per-call device-selection wrapper remain Python. Neither stage
establishes original Windows scheduling parity.

Rust HID source conformance
compares native codec output with bounded original instruction execution:
512 serial/nonce CRC cases, 512 nonce copies, 1,024 keepalive payload assemblies,
512 predictor reports and two initial-request stack-canary cases. The initial
request's unspecified bytes 13–59 are deliberately zeroed in Linux, so that
check compares only the initialized original fields. Keepalive payload checks
cover report bytes 4–59, not the full original enumeration/header/send path.
No native vendor process or physical device call runs in these verifiers.

HID migration validation
records driver failure/identity tests, 5,355 descriptor inputs compared through
both public descriptor functions, C-header ABI comparison, adapter lifecycle
tests, and full default/Rust-selected regression suites. Both full suites keep
actual HID and USB I/O explicitly Python for their synthetic syscall fixtures;
the new driver separately runs against an injected Rust kernel. Live Rust HID
wake, sustained keepalive, serial/port selection and unplug behavior remain
unverified. No production launcher, VRCFaceTracking module, or active process
was switched to the native driver.

## Native HID keepalive worker

`sranipal-hid::worker` now owns the keepalive thread, explicit start/readiness,
status counters, reply scheduling and shutdown. `SRANIPAL_LINUX_KEEPALIVE=rust`
selects this worker independently of codecs and numerical backends. Its default
is `python`. The eye service requires `SRANIPAL_LINUX_HID=rust` with a native
worker and preflights its symbols before opening either device. A Python worker
can still use the native HID driver independently. Custom Python clocks are
rejected by the native worker before ownership transfer; native deadlines use
the system monotonic clock. No Python callback executes in the worker loop.

Creation sends no report and starts no thread. The caller first validates the
HID interface, physical port and serial through the existing startup path.
Explicit start optionally sends the initial status request before signaling
readiness. Valid and ignored input counts, status-code counts and successful
request/reply counts retain the Python diagnostics interface. Replies keep the
current Linux policy: 100 ms read deadlines and at least 500 ms from completion
of the last successful reply. This is a port of the Linux policy, not evidence
that Windows uses the same scheduling. Counters saturate at uint64 maximum.

Owned creation consumes the HID ID and moves its device into a new ownership
cell; cached callers cannot close the transferred descriptor. Borrowed creation
shares the original owner and leaves close responsibility with its caller.
Read disconnects retain their separate failure type. An uncertain feature
write is not retried or relabeled as an input disconnect. The first failure is
preserved if cleanup also fails. Thread-spawn failure retains the owned handle
until explicit cleanup or finalization.

Stop requests termination and waits separately. A timeout leaves the worker,
descriptor and in-flight ioctl intact; the caller can wait again. Snapshot and
stop requests do not wait on the transport mutex. Successful stop joins the
thread after cleanup. Finalization requests stop and retires the worker ID;
it cannot claim termination while kernel I/O remains blocked. A running thread
retains its transport until completion. The Python adapter pins its library and
does not hold a Python lock across readiness/stop waits. Retired libraries stay
loaded for process lifetime to cover detached native threads.

Worker migration validation
records native thread tests for readiness, scheduling, malformed reports,
disconnects, uncertain writes, stop timeouts, finalization, spawn failure,
cleanup failures/panics and concurrent stops. A separate test runs the worker
through the production Rust HID driver against an injected kernel, checking
owned/borrowed handles and exact emitted reports. C ABI tests cover snapshot
layout, registered-worker lifecycle and argument/output boundaries; Python
tests cover selection, library retention, ownership, error mapping and concurrent
wait/stop calls. These are offline tests. Native keepalive wake, sustained use
and unplug handling on the headset remain unverified, and launcher defaults
remain unchanged.

## Native facial image capture

`sranipal-v4l2` now owns Linux single-plane facial capture: opening and verifying
the selected camera, capability/format negotiation, mmap buffers, streaming,
deadline waits, frame copying, diagnostics and cleanup. The independent
`SRANIPAL_LINUX_V4L2=rust` setting selects it through `FacialV4L2Capture`; its
default is `python`. It does not select Rust inference or numerical processing.
The service preflights the native symbols before discovery or capture probing.
Native capture requires system clocks and I/O; Python-injected syscall fixtures
continue to use the Python backend. The native timeout is bounded to one day.

Opening binds the character device's major/minor to the selected sysfs
interface, video index, USB identity and optional serial, then checks capture
and streaming capabilities. This phase does not change camera format or start
the stream. The native mapping owner implements progressive 400x400 YUYV,
bounded row/image/buffer sizes, four requested buffers and a returned pool of
2–32 buffers. Padding is stripped while copying a dequeued frame into owned
memory. No mapped camera view escapes through the C or Python interface.
The Linux API comes from the [V4L2 mmap documentation](https://www.kernel.org/doc/html/latest/userspace-api/media/v4l/mmap.html)
and installed kernel headers, rather than Windows DirectShow structures.

Each read drains at most one pool of ready buffers and returns the newest
complete frame. It requeues all known dequeued buffers in reverse order, even
when parsing or copying fails. Invalid/duplicate indexes, non-progressive
frames, oversized payloads and malformed monotonic timestamps fail capture.
Damaged and short frames are counted and skipped without extending the read's
original deadline. EINTR/EAGAIN input waits retain that deadline. Deadlines
bound polling; ioctl completion remains controlled by the kernel. A timeout
keeps streaming; fatal capture/requeue errors require a new owner. Publication
sequence advances only after successful copying and requeue. Native counters
preserve driver gaps, wrapping sequences, discontinuities, superseded frames,
monotonic timestamps, timestamp source and frame age. Reported FPS is queried
without setting the frame interval.

By default, the existing Python UVC extension selection, report negotiation,
eleven sensor settings, packing query and Start/Stop/Release exchanges remain
in use with native capture. They
borrow the native-owned fd while the adapter holds its exclusive lock. No
Python callback runs inside native frame acquisition. This bridge preserves
the existing sensor/capture order. The separate native UVC selection described
below now ports that transport and sequencing too. Automatic camera enumeration and TRY_FMT probing have their own optional
Rust backend, described below. The [UVC driver documentation](https://www.kernel.org/doc/html/latest/userspace-api/media/drivers/uvcvideo.html)
describes this separate extension-unit interface.

Close serializes with an active read. Cleanup attempts every registered step;
native cleanup returns its first failure and never retries close. If
STREAMOFF fails, releasing the buffer pool retains both fd and mappings so
later Python sensor cleanup cannot accidentally use a recycled descriptor.
Final native close then retires the fd before unmapping. Ordinary cleanup
stops capture and unmaps before closing. This accounts for the fact that
[STREAMOFF clears the capture queues and ends active DMA](https://www.kernel.org/doc/html/latest/userspace-api/media/v4l/vidioc-streamon.html).
Capture finalization also retains the owner/control objects until cleanup
finishes; explicit close reports its errors.

V4L2 migration validation
records native tests against an injected kernel/mapping implementation, C-header
comparisons for all nine ioctls and key struct offsets, ABI bounds checks,
Python adapter lifecycle/error tests and simulated frames passing through both
lip models to SDK data and previews. Native driver tests use no video device;
adapter tests use a fake C boundary. The built-library calls test ABI/invalid
paths, not a real mmap capture. Full regressions keep the native device selectors
off for their existing Python syscall fixtures. Live Rust capture, device
reconnect, sustained frame rate and end-to-end performance remain unverified.
The Python launcher defaults and installed VRCFaceTracking modules are unchanged.

## Rust facial UVC controls

`SRANIPAL_LINUX_UVC=rust`, together with `SRANIPAL_LINUX_V4L2=rust`, now selects
native sensor controls. Both default to `python`; numerical selections do not
change them. The service and capture factory reject incompatible selections
and missing symbols before discovery/open. Native controls accept the internal
`query_facial_packing` option instead of a Python packing callback. The runtime
selects that option automatically for `--packing query-uvc`. This remains an
experimental native path; the working Python launch command is unchanged.

The safe core parses bounded USB descriptors and selects a unique VideoControl
extension by active configuration, alternate zero, original GUID and selector
2 support. The capture owner rechecks the opened fd's identity before reading
its USB descriptors, negotiates GET_LEN/GET_INFO, and requires a 64- or 384-byte
control for facial sensor configuration. The native ioctl layout is compared
with installed Linux headers. The transport follows the
[Linux UVC query API](https://www.kernel.org/doc/html/latest/userspace-api/media/drivers/uvcvideo.html#uvcioc-ctrl-query-query-a-uvc-xu-control):
GET_LEN uses two little-endian bytes, GET_INFO one byte; GET/SET use the
negotiated control size. Linux errno propagates immediately without retries.

One native owner and mutex now cover the eleven register writes, optional
independent packing negotiation, V4L2 preparation, Start exchange and cleanup.
Full configuration sends Start after STREAMON; enable-only sends its single
SET before STREAMON. Managed owners reject manual prepare/start/stop/borrow
calls through the C ABI, so cleanup goes through the complete native close.
Configured cleanup sends Stop, stops capture, releases mappings, writes sensor
release and sends the final disable before closing the fd. Failed STREAMOFF
keeps the fd usable for sensor cleanup, then retires it before unmapping.
Every pending cleanup step is attempted once; primary and cleanup errors are
recorded separately. Failed startup closes resources but leaves diagnostics
available until the opaque owner is retired. Packing-query failures retain a
fatal error type instead of triggering implicit capture reconnect.

The core exchange reproduces both recovered HRESULT retry layers, including
SET mutations, carried inner GET buffers, fresh outer GET buffers, signed
nonzero failures and the final shifted reply with its original last byte.
These retries are testable through pure scripted replay; they do not convert
Linux errno into retryable HRESULTs. Registers and mode queries require the
completion marker. Stream switches retain the working Python policy of
accepting successful GETs without that marker, with first video-frame delivery
still required to establish a working capture.

Source comparisons record 40
native outer-exchange cases against bounded original instructions, 40 composed
lower/outer cases against the separately source-verified Python helpers, and
original setup/release/stream reports at both control sizes. The composed mode
reference also reruns 36 original instruction cases. The
REA export and
mutable-buffer reference checks
preserve the underlying investigation. Windows helper/device boundaries are
mocked; none of these comparisons runs a vendor process or touches a headset.

Migration validation records
fault-injected native sensor lifecycle tests, descriptor differential cases,
C ABI/bounds checks, adapter cleanup/error tests and simulated native capture
feeding both lip models and SDK output. Full regression suites keep device
selectors on Python for their existing mocked syscall fixtures. Live Rust
sensor startup, stream shutdown, reconnect and performance remain unverified.
Camera discovery and TRY_FMT probing now have a separate native selection,
described below; the high-level runtime still uses Python.

## Rust facial discovery and format probing

`SRANIPAL_LINUX_FACIAL_DISCOVERY=rust` independently selects native sysfs
inventory, stable camera IDs, preferred/explicit/automatic selection, reconnect
identity matching and read-only format probing. It defaults to `python` and
is independent of numerical processing, UVC controls and capture ownership.
The service preflights its ABI before discovery, including when a custom
inventory callable supplies candidates. Importing/loading it opens no device.

Inventory reads `class/video4linux/videoN`, the resolved interface and first USB
ancestor, keeping the optional video index and raw serial bytes. It retains the
existing priority and lexical node ordering. The stable SHA-256 camera ID
matches Python's compact ASCII-escaped JSON tuple, including Unicode surrogate
pairs and serial hex, and excludes the current video-node number. A changed
node number therefore does not alter identity. Each C inventory call produces
a complete fresh observation; a larger-buffer retry never returns a truncated
list. No file descriptor is retained by inventory or selection.

The native probe opens only `O_RDONLY|O_NONBLOCK|O_CLOEXEC|O_NOFOLLOW`, rechecks
the opened character device against the candidate, calls QUERYCAP and TRY_FMT,
and closes once. It never configures the sensor or allocates capture buffers.
It requests progressive 400x400 YUYV and checks the returned tuple exactly.
Per-node capabilities take precedence when the device-capability flag is set.
ENOTTY means an unknown format and EINVAL an incompatible format; other errors
propagate. This follows the documented
[TRY_FMT behavior](https://www.kernel.org/doc/html/latest/userspace-api/media/v4l/vidioc-g-fmt.html)
and [per-node capability rules](https://www.kernel.org/doc/html/latest/userspace-api/media/v4l/vidioc-querycap.html).
Kernel calls control their own completion latency; no new wall-clock guarantee
is implied by read-only probing.

Automatic selection probes all candidates at one priority before moving to the
next. A unique confirmed format wins over unconfirmed siblings; an unconfirmed
candidate is eligible only when confirmation was not required. Identity changes
and disappeared nodes are skipped, while permission, busy and other errors stay
visible. Multiple equal eligible candidates remain an error. Reconnect first
filters by original interface, USB identity and name, plus index/serial when
originally known; only matching siblings can be probed. A unique reconnect match
is still reverified when capture opens it. Reconnect timing and retry ownership
remain in Python.

Original selector evidence
records 507 bounded instruction cases. The source uses two first-match passes:
0bb4:0321 or exact `HTC Multimedia Camera`, then exact `USB Camera-OV580`.
The fallback USB ID alone does not qualify. Native classification matches 300
additional original selector comparisons.
The Linux ambiguity rejection, identity binding, sysfs discovery and TRY_FMT
policy are intentional platform adaptations, not claims of Windows enumeration
parity. The original helper failure/stale-buffer behavior is not emulated by
sysfs reads. REA evidence is retained in
the discovery export.

Native inventory bounds directory entries to 4,096 and candidates to 1,024;
metadata reads, interface/root paths and raw serials to 4,096 bytes, camera
names to 256 bytes and index values to unsigned 32-bit values. Unsupported
metadata is rejected or its entire entry is skipped; oversized known identity
fields are not silently dropped to make a weaker candidate. UTF-8 paths and
names are required. These bounds are stricter than the unrestricted Python
metadata parser and cover the supported Linux sysfs records.

Migration validation
records temporary sysfs fixtures, differential camera IDs, native policy and
fault-injected read-only probe tests, C-header comparisons and adapter tests.
The full default and numerical/protocol Rust regression suites keep device
selectors on Python for their existing syscall mocks. No physical camera was
enumerated/probed for this validation, and no live Rust acquisition or
reconnect claim follows from these results. The standalone runtime below integrates discovery, sensor control and capture.

## Rust eye SDK frame projection

The camera-based eye pipeline selects the projector together with
`SRANIPAL_LINUX_EYE_NUMERICS=rust`. It copies an associated measurement frame,
applies the SDK's per-eye openness, wide, squeeze and frown assignments, and
preserves the measured gaze, pupil data, validity and padding. Both normal
prediction and prediction bypass use the stream's selected backend. The
projection runs after inference and does not change how eyelids are estimated.

Two Windows consumer SDK builds supplied the reference for the field mapping.
For each build, 500 cases varied all four combinations of per-eye origin
validity, the measurements, frame padding and signed metadata. Rust matched the
entire 240-byte frame in each case. The C API also checks input lengths and
can write into an overlapping output buffer. An offline pipeline test checks
the Rust and Python frames and numerical histories before, during and after
prediction bypass. See the 1.3.2.0 comparison
and the 1.3.0.8 comparison.

In a separate playback, the real SRanipal Linux module received 37.5% left
and 62.5% right openness for half a second, then received the reversed pair
while gaze continued changing. The trial supplied known expression values
directly to the projector. Measuring how accurately the eye camera estimates
those values requires a wearer. VRCFaceTracking eye trial

## Standalone Rust facial runtime

Build the release binary from the project directory. Select the Rust facial
producer and the camera-based eye mode with the following commands.

```sh
cargo build --manifest-path rust/Cargo.toml --release --locked --bin sranipal-facial
./start-tracking --rust-facial --eye-images
```

The launcher selects the VIVE Facial Tracker, queries its packing and starts native
V4L2 acquisition. The producer runs the original lip graph once per image and
maintains independent v1 and v2 numerical histories. It publishes both SDK
frame files, including packed camera previews, using the same per-version
writer locks as Python. A reconnect uses the original camera identity,
starts a new camera counter and preserves both prediction histories.

Both the Python and Rust facial producers announce a successfully opened
camera. The standalone host accepts SDK initialization for the selected lip
versions before the first image finishes processing. Until the producer publishes that image, both getters return
`DATA_NOT_FOUND` and preserve the caller's weights and preview buffer.
The first complete publication retires the startup announcement. The regular
frame freshness check then applies, including during camera recovery. The
rebuilt SDK and both original Windows SDKs returned identical public records
and previews in the offline startup comparison.

With `--hosted-input`, the producer supplies the packed image, capture timestamp
and 30 raw model outputs over the local facial input socket. The Python ViveSR
host uses those inputs to run the camera and prediction modules that each client
starts or stops. Registered C SDK clients can read the resulting module data.
The VRCFaceTracking adapter reads the continuous weights and preview together
through `SRanipalLinux_GetLipFrameWithPreview`. Direct standalone operation,
capture timeouts, retry limits and offline replay options are listed by
`rust/target/release/sranipal-facial --help`.

The SDK replay covers both
versions, half swapping, a changing expression after warmup, timestamp wrap,
stale frames, signal handling and lock ownership. The registered SDK test omits
images from the frame files and checks both getters return the correct images
across a Rust producer restart. The VRCFaceTracking replay
uses the installed application’s module process with the rebuilt module in a
temporary streaming session. These runs exercise synthetic camera input. Real
camera cadence, capture-to-output latency, physical reconnect and in-game
expression quality still need measurements using the Rust producer.

For the physical facial trial, wear the tracker and run
`.venv/bin/python tools/headset_test.py --run lip --rust-facial --configure-facial-sensor --check-vrcft`.
The trial reserves the normal facial outputs before probing, then reads both
SDK versions from a temporary output directory. Passing requires fresh output,
changing pixels, moving expressions in both versions and, when requested,
matching VRCFaceTracking updates.

## Standalone Rust eye replay

`sranipal-eye-replay` processes a regular capture file into SDK v1 and v2 eye
data. It reads the timed-eye files produced by the Python eye service, including
the per-event signed clock offset, recorded association policy and
partial-measurement setting. Raw service messages and USB envelope captures
require an explicit clock offset. The output directory is required so playback
can run alongside the live service in a separate directory.

```sh
cargo build --manifest-path rust/Cargo.toml --release --locked --offline --bin sranipal-eye-replay
rust/target/release/sranipal-eye-replay --input /path/to/recorded-eye.events \
  --assets "$ASSETS" --frame-dir "$(mktemp -d)"
```

The producer converts wearable gaze, pupil, validity and timing fields, pairs
stereo images, executes the locally installed eye model and publishes the measured
verbose record, packed preview and both versions' prediction results. The
HTC buffer policy starts from a zeroed image and holds the last stereo pair
between image events. Repeated pixels reuse inference while the predictors
continue advancing. Wearable-only captures need no model assets. Both SDK
getters retain the signed sequence and timestamp. The replayer releases its
writer lock and removes its frame on exit. Its JSON summary reports publication,
decode rejections, model cache use, the latest foveated callback and the original
pupil-position heuristic for calibration. Missing pupil positions can leave the
heuristic unknown. Use `--help` for raw envelope formats, pacing and the final
frame hold.

The eye SDK replay compares
synthetic events to the independent Python pipeline through all four association
policies. The test reads legacy and v2 getters, image capabilities and preview
bytes from the C SDK. It also checks that a competing producer cannot take
ownership of a published frame. The
VRCFaceTracking replay feeds changing
synthetic stereo images through the Rust model. The module received independent
intermediate openness for both eyes alongside moving gaze. The test matches
the eight unified eye values to identifiable SDK samples. The Python eye service acquires live stereo images and can select the native clock path. Calibration accuracy and
in-game Rust tracking quality require hardware measurements.

## Eye clock scheduling in the live service

Set `SRANIPAL_LINUX_EYE_CLOCK=rust` to use Rust for periodic sampling, SDK
time-sync requests, the input polling turn between attempts and the age check on
wearable measurements. Each service instance retains its backend selection.
Python remains the default. The service's diagnostic snapshot reports
`clock_backend` and `native_usb_clock_sample`.

With `SRANIPAL_LINUX_WIRE=rust`, the estimator owns its ten-sample history in
Rust. With the system monotonic clock, the wearable age check reads the selected
sample and offset together under the native estimator lock. Separately,
`SRANIPAL_LINUX_USB=rust` lets the native USB owner timestamp each selected
clock exchange in integer microseconds, including both halves of a legacy
exchange. Transfers continue to use the negotiated method and existing
deadlines. The standalone SDK socket and the combined host use the same request
queue as before.

The offline service-clock comparison
uses a simulated transport and the real C SDK. Periodic and requested exchanges
preserved input polling under timeouts. Both backends returned the same statuses
on all nine SDK cases. A second Windows DLL comparison
checked the attempt count and final SDK status against the original retry loop
on 104 supported request patterns, including success on the 999th exchange.
A slow completed exchange acknowledged the request and
retained the previous offset. The freshness check dropped late measurements,
kept the available stereo pair and resumed gaze publication on refresh. Native
USB tests also checked host timestamp ordering and before/after-submission
failures on an injected kernel. Measuring drift and recovery under live USB
load still requires a headset trial.

## Eye device discovery and reconnect

`SRANIPAL_LINUX_EYE_DISCOVERY=rust` selects native Linux USB and HID inventory,
port and hub selection, and reconnect decisions in the eye service. Python is
the default. Each service run keeps its selected backend across retries and
reports it as `discovery_backend` in diagnostics. The Rust inventory reads
sysfs. Opening devices and issuing commands remain separate operations.

With `--reconnect-after-streaming`, the supervisor records the first streaming
unit’s USB port and serial, plus the HID identity when available. A new USB
node number is allowed at the same physical port. The session checks the
unit serial before it can publish recovered gaze. An adjacent tracker,
ambiguous selection or a mismatching serial cannot replace the bound unit.
With `--reconnect`, the operator supplies the required identity up front.
Both modes honor the trial deadline and retry limit. SIGTERM and Ctrl+C
interrupt retry waits and request acknowledged shutdown during streaming.
If a returning HID node appears before its user permissions take effect, the
service reselects the bound port within the same wait budget as USB discovery.
It verifies the HID serial before starting the keepalive worker.

In the SDK reconnect comparison,
both backends opened nodes 007 and 019 in a simulated sysfs tree. A single SDK
registration saw sequence 41, received status 13 while disconnected, then saw
sequence 73 from the returning unit. A different serial at the same port
produced no second frame. In the VRCFaceTracking trial,
one isolated module process matched 16 distinct binocular samples before
removal and 16 after recovery. All 29 updates observed beyond the 500 ms
freshness window marked the eight monitored eye values invalid. The tests
used a simulated USB transport and the real SDK and module process. In a
two-channel trial, the module
delivered 14 distinct synthetic facial samples during eye unavailability.
Jaw openness ranged from 0.125 to 0.75. Joint eye and mouth output resumed
when the eye unit returned.
Physical reconnect and power-cycle behavior still need headset validation.

## Rust platform eye startup

With `SRANIPAL_LINUX_WIRE=rust`, the Python eye service delegates the
platform startup metadata sequence to Rust. After the tracker grants
normal access, Rust validates the unit serial and negotiated protocol
version, reads the integration properties and tracker state, and optionally
reads the stream catalogue. The service then resumes its configured
calibration, output-frequency and subscription steps. It checks the
metadata library ABI before device discovery.

Ten simulated USB sessions compared the opt-in path with the default Python
service, including a mismatched serial, a late reply and malformed fields.
The comparisons cover outbound bytes, retained diagnostics, asynchronous
notifications and both C SDK frame payloads. A separate reconnect trial
kept an SDK registration open. Gaze resumed for the same serial and a
different serial at the same port was rejected.
Metadata and SDK comparison.

The standalone Rust runtime also supports ordinary wearable startup from an
open platform channel. It negotiates the protocol, checks the device's access
state, reads metadata, and requests the selected wearable fields. If the
device requires a separate authorization exchange, startup returns
`AccessRequired`. A refused subscription releases the transport. The runtime
hands the original request broker, USB framer and any gaze packets following
the final acknowledgment to the stream driver. Shutdown continues with the
next request ID from the same broker.

The offline trace executable exercises this path with `--startup-wearable`.
In the replay, the first gaze arrived alongside the subscription acknowledgment
and the next packet crossed the startup boundary in fragments. Both SDK
versions returned the same frame bytes as the Python service. These commands
reproduce the comparison without a headset.
Wearable startup trial.

```sh
cargo build --manifest-path rust/Cargo.toml --locked --release --bin sranipal-eye-stream
PYTHONPATH=src:tests SRANIPAL_TEST_LIBRARY="$PWD/build/native/libSRanipal.so" \
  .venv/bin/python tests/test_rust_wearable_startup.py --report
```

## Rust streaming after eye session startup

The native `EyeDriver` reads from an already-open USB transport, runs the
negotiated clock exchange, associates wearable measurements with stereo
images, runs both eye predictors and publishes the SDK frame and preview.
The session owner supplies its negotiated stream IDs, USB framer and clock
estimator. This preserves input split across the final startup read. Other
message types and unsubscribed streams retain their headers and payloads.
The owner can dispatch control replies in wire order before the driver
publishes any measurements from the same USB read. A terminal reply retires
the stream and clears its SDK output. The live launcher uses the Python
service for eye startup, subscription management, calibration and the
combined ViveSR host.

Wearable data waits for a usable clock offset. When a selected clock sample
expires, images can still update while gaze publication waits for a new
offset. If a clock exchange uses up its deadline, the next turn services the
queued USB input first. Both input and output use the host monotonic clock.
The transport adapter supports the supplied usbfs device and an injected
transport for offline testing.

Latest-image and matching-frame-ID policies can bound the age of each eye
image and pending measurement. Timing starts at host arrival. The eye stream
also applies camera gaze sensitivity changes to the eighteen One Euro filters
at the original camera's millisecond tick granularity. An identity-verified
reconnect retains predictor history and the sensitivity setting. A new camera
starts its gaze filters in bypass. A regression test compared a recovered
predictor's complete SDK frame to uninterrupted processing after warmup.

`sranipal-eye-stream` drives this loop with scripted USB fragments and clock
exchanges. Its input, options and reporting format are listed by `--help`.
From the project directory, these commands build and compare it offline.

```sh
cargo build --manifest-path rust/Cargo.toml --release --locked --bin sranipal-eye-stream
PYTHONPATH=src:tests SRANIPAL_TEST_LIBRARY="$PWD/build/native/libSRanipal.so" \
  .venv/bin/python tests/test_rust_eye_stream.py --report
```

All four image-association modes matched the Python service's frame
sequences and clock drops on scripted fragmented USB transfers. Of 61 SDK
payloads, 45 matched byte for byte. Measured fields and preview pixels matched
in every frame. The largest absolute difference among prediction outputs was
`4.18e-7` (rounded up). Both C SDK versions read the final frame in each mode, and the
last frame was removed on disconnect. Live throughput and headset accuracy
still require measurement. SDK stream comparison.

In a separate trial, one VRCFaceTracking module process received changing
gaze and fractional left and right eyelid values from the Rust stream.
Eye values became unavailable after the SDK freshness window and resumed
after clock refresh. The trial used synthetic camera and wearable input
and the locally installed eye model. VRCFaceTracking stream trial.

### Acknowledged eye shutdown

The established session can hand its transport and request broker to
`EyeDriver::start_shutdown` once device controls and calibration are idle.
The driver unsubscribes each accepted stream in reverse order and waits for
its matching reply before sending the next request. It preserves partial
USB input across the transition. The last frame stays available to both SDK
getters within their normal freshness window. The driver stops publishing new measurements immediately.
The final acknowledgment closes the platform channel and removes the frame.
A timeout, refused request, short write or disconnect releases the transport
and the frame writer. The caller receives the failure without retransmission.

The comparison below exercises eight shutdown scenarios on simulated USB.
Python and Rust sent identical request bytes. Both SDK getters returned the
last published sequence during pending shutdown and `DATA_NOT_FOUND` after
every terminal outcome. A new writer could then acquire the frame directory.
Shutdown comparison.

A separate trial kept one VRCFaceTracking module process connected while
Rust closed the eye session. The C SDK reported missing eye data immediately
after the final acknowledgment. After the module's freshness window, its
updates marked all eight eye fields unavailable while still delivering
changing jaw values from the synthetic facial publisher.
Joint shutdown trial.

```sh
cargo build --manifest-path rust/Cargo.toml --release --locked --bin sranipal-eye-stream
PYTHONPATH=src:tests SRANIPAL_TEST_LIBRARY="$PWD/build/native/libSRanipal.so" \
  .venv/bin/python tests/test_rust_eye_shutdown.py --report
```

### Calibration transactions through the SDK

With `SRANIPAL_LINUX_WIRE=rust`, the platform eye service uses the Rust
calibration state machine. It tracks one request from submission to its
matching reply, retains the original device status, and decodes per-eye
results and opaque profile blobs. An expired write leaves calibration in
an uncertain state until the caller supplies the observed tracker state.
A failed profile read returns to its previous state, so gaze and subsequent
control requests can continue.

The offline comparison launches the compiled SDK's `LaunchEyeCalibration`,
runs the five-target presenter against a simulated display, and fragments
the simulated tracker replies across USB reads. Python and Rust sent the
same request bytes for all five completed launches. Cancellation before the
first target returned 2002 with zero calibration writes. Both implementations
returned the same SDK codes for rejected targets and rejected computation.
Only the successfully completed sequence saved calibration history. A separate
recovery run read the same gaze frame from both SDK getters while a calibration
write was uncertain. SDK calibration comparison.

In Rust wire mode the dispatcher uses the native status conversion for
acknowledged calibration commands and the profile-restore reply after stop.
The isolated Windows status routines agreed with Rust across 9,684 command
and status combinations, 1,067 restore cases and 35 inputs to the final HTC
SDK error switch. The SDK launch trial also checked that its dispatcher used
the Rust conversion. The three reference verifiers in `tools/`,
`verify_calibration_status.py`, `verify_calibration_response_status.py` and
`verify_calibration_restore_status.py`, accept `--backend rust`.
Windows status comparison.

The standalone SDK host forwards calibration commands to the producer that
owns the eye connection. With `sranipal-host --live`, the native Rust producer
executes them on the same USB channel used for gaze. The Linux SDK received
fresh gaze samples during a pending Start and observed the simulated device's
rejection of a point as 1026. A separate SDK launch exercised the bundled
Python presenter on a simulated display. Real headset visibility, calibration
accuracy and profile retention after a power cycle remain open. Native USB and presenter trials

```sh
cargo build --manifest-path rust/Cargo.toml --release --locked -p sranipal-ffi
PYTHONPATH=src:tests SRANIPAL_TEST_LIBRARY="$PWD/build/native/libSRanipal.so" \
  .venv/bin/python tests/test_native_launch_calibration.py --report
```

### Saved calibration profiles and reconnect

The platform eye service uses native file I/O, checksums, and restore decisions
when Rust wire mode is selected. Both implementations read and write the same
Linux v1 and v2 files. A v2 checksum covers the tracker serial, profile ID and
opaque payload. A legacy v1 file carries a payload checksum and can be applied
with an explicitly matched serial. Automatic restore requires a bound v2 file.
The Rust reader accepts Unicode scalar values for serials. The legacy Python
v1 writer also accepted isolated surrogate code points, which cannot occur in
the headset's ASCII serial.

A changed-profile notification can arrive during an outstanding read. In
the cross-backend trial, the service discarded the superseded result, saved
the latest profile and restored it on reconnect before publishing gaze.
All four combinations of Python and Rust writers and readers produced the
same archive, USB requests and SDK frames. A separate Windows-format profile
was imported for the stop operation. The SDK waited for its apply reply and
returned either success or error 1026 according to the device response.
Cross-backend SDK trial.

Rust matched 36 startup decisions and 107 Windows calibration payload reads
against isolated instructions from the original platform service. The Windows
file supplies the ID and opaque data. The importing caller supplies the
source headset serial. Windows profile comparison.

The standalone Rust eye startup owner can also restore a saved profile.
With `--startup-wearable`, the trace accepts `--startup-calibration saved-profile`
or `reference`. The default is `off`. The saved-profile policy preserves the
device's current calibration when the local profile is missing or its ID is
zero. Reference mode can issue start and stop to reproduce the Windows
empty-profile sequence. Both policies use the verified serial to select a
file. `--calibration-dir DIR` overrides the usual per-user calibration directory.

The standalone comparison covered 17 startup scenarios. The maximum supported
1,048,541-byte profile produced 257 transfers identical to Python's. Both SDK versions read gaze
after the device acknowledged the upload and after it explicitly refused the
upload. The latter preserved the saved archive and exposed the device status.
A lost apply acknowledgement
or a refused stop after an accepted start closed the transport with the write
marked unconfirmed. Headset acceptance, reconnect behavior on physical USB,
and changes in gaze accuracy still need a physical trial.
Standalone startup trials.

```sh
cargo build --manifest-path rust/Cargo.toml --release --locked -p sranipal-ffi
cargo build --manifest-path rust/Cargo.toml --release --locked --bin sranipal-eye-stream
PYTHONPATH=src:tests SRANIPAL_TEST_LIBRARY="$PWD/build/native/libSRanipal.so" \
  .venv/bin/python tests/test_rust_calibration_profiles.py --report
PYTHONPATH=src:tests SRANIPAL_TEST_LIBRARY="$PWD/build/native/libSRanipal.so" \
  .venv/bin/python tests/test_rust_startup_profiles.py --report
```

### Saved gaze rate and device control

The platform service's Rust wire backend reads and writes the same four-byte
per-headset frequency file as Python. An interactive change saves the requested
Hz after an empty success reply from the tracker. Ten simulated USB trials
exercised the control socket across both backends. They covered accepted,
refused, malformed and missing acknowledgements, plus a failed disk save after
a successful device update. The last case preserved the old file and a query
read back the new rate from the tracker. [Device-control tests](../tests/test_rust_advanced_frequency.py).

For a standalone offline trace, `sranipal-eye-stream --startup-wearable`
accepts `--restore-frequency` and an optional `--frequency-dir DIR`. After
calibration, native startup checks that the tracker advertises multiple modes,
reads the list again and selects the first matching mode. A zero mode in that
slot makes the saved rate unavailable. A timed-out rate write is reported as
uncertain. Startup can then subscribe to gaze, carrying that uncertainty into
the streaming session.

The trace also reports the most recent rate notification from the tracker in
`notified_output_frequency`. A setter acknowledgement alone leaves this field
empty. A valid notification before gaze subscription carries into streaming.
A malformed message increments `rejected_frequency_notifications` and preserves
the last valid Hz value. The SDK continued publishing gaze in both notification
trials. Notification and SDK replay.

The differential test covers 24 scenarios, including a changed advertisement,
4,094 modes, replies fragmented across a deadline and calibration refusal before
frequency restoration. All 24 scenarios reached gaze and produced identical USB
writes and the same first frame in both compiled SDK versions. Measuring the
headset's physical sampling rate still requires a hardware trial. Startup replay.

### Standalone stereo eye acquisition

From the project directory, request the image stream for the combined standalone
host or the direct eye producer with one of these commands:

```sh
rust/target/release/sranipal-host --live --eye-images --assets "$ASSETS"
rust/target/release/sranipal-eye --live --eye-images --assets "$ASSETS"
```

The producer loads the eye model before opening a device. After the wearable
subscription succeeds it requests the limited image stream (0x50b) if the
tracker advertised it. Only a matching successful reply admits subsequent
images. An absent stream or a definitive image-access denial leaves both SDK
versions on wearable measurements. Other explicit errors stop the generation
and release acknowledged streams. A lost reply leaves the write unconfirmed.

Accepted images join the gaze measurements on the same USB connection and feed
the legacy and v2 eyelid predictions. The first gaze frame can precede the first
complete stereo pair. As in the Python HTC buffer, that frame sees an empty image.
Per-generation reports count startup image packets, streaming image packets,
complete pairs, rejected images, model evaluations and cache hits. On a verified
reattachment the camera starts with a fresh pair buffer and clock. The predictor
retains its numerical history, including across a wearable-only generation.

Offline USB tests checked the public Linux SDK outputs and preview pixels
against Python and observed fractional eyelids in the VRCFaceTracking module.
Package 0.1.2 also updates a running SDK session when a returning producer
changes its image capability. The physical Vive still requires a native trial.
This command relies on the device granting the ordinary subscription. The
previous physical camera result used the Python platform session.
Verification results.

Two original Windows SDK builds ran against the Rust host in headless Wine.
Their public v2 getter and callback returned gaze and the wearable eyelid values
from the camera module. Each build's direct camera and prediction module reads
matched the stereo pixels and both sets of model outputs, including fractional
eyelid openness. The largest difference from Python was 0.00000066. Legacy
initialization returned 1035 in headless Wine, and the public legacy eye and
combined image getters returned -2. Public legacy reads still need verification.

Two 12-second release-build USB simulations delivered all 1,440 scheduled gaze
frames and 720 changing stereo pairs per run. The observed publication rate was
120.05 Hz in both trials. The 95th
percentile from scheduled input to visible output was 5.38 ms and 5.49 ms.
Four frames in the first run and one in the second took longer than the 8.33 ms
gaze interval. The VRCFaceTracking module matched 931 and 923 distinct SDK
sequences respectively. The clock starts at simulated input availability.
These figures exclude physical camera exposure, USB transport and avatar rendering.

Run the same offline measurement with the release host, Linux SDK and rebuilt
VRCFaceTracking module available. The fixture uses up to four CPUs and cycles
three 200×200 stereo poses through the real acquisition and inference code.

```sh
PYTHONPATH=src:tests .venv/bin/python tests/measure_standalone_usb_stereo.py --report
```

### Standalone Rust wearable eye producer

`sranipal-eye` defaults to one connection to an enumerated Vive Pro Eye.
It reserves the eye SDK output, selects the USB port, checks the identity of
the opened device, reads its metadata, probes the tracking clock and opens
the platform channel. The same device and request broker carry the gaze subscription through
frame publication and acknowledged shutdown. `--live` selects device input.
`--duration` bounds the run and the final JSON records the outcome.
A stop during subscription setup waits for the outstanding reply. If the
tracker accepts the subscription, the producer unsubscribes before closing
the channel. If confirmation expires, the report flags the unknown outcome.

```sh
cargo build --release --locked --manifest-path rust/Cargo.toml --bin sranipal-eye
rust/target/release/sranipal-eye --help
```

The ordinary acquisition comparison used a temporary sysfs tree and an injected
USB kernel. It checked the published gaze in both compiled SDK versions with
the Ctrl1 and legacy clocks. A separate command test ran the production
executable in a private device namespace with absent, ambiguous and invalid
devices and an already active eye writer.
SDK acquisition results and
[isolated command test](../tests/test_rust_eye_device_cli.py).

An isolated VRCFaceTracking module received gaze from this producer in a
60-frame simulated trial, then reported unavailable eye values after shutdown.
The native executable uses wearable measurements for gaze, pupils and eyelid
state. The Python launcher supplies camera-based gradual eyelids and the
combined ViveSR host. Physical startup, wake-up, sustained capture and
reconnection using the standalone Rust eye producer remain unverified.
VRCFaceTracking trial.

#### Native wake-up and recovery

The standalone equivalent of the launcher’s wearable discovery and recovery
options is `sranipal-eye --live --device-wait 10 --wake-on-discovery
--reconnect-after-streaming`. It keeps the eye SDK writer lock from initial
discovery through teardown, including gaps between connections. Each retired
generation removes its eye frame. `--duration` bounds the whole run and
`--reconnect-attempts` can limit the number of retries. To supply a known
USB identity in advance, use `--reconnect --sysfs-name PORT
--expected-unit-serial SERIAL`. The help lists the remaining options.

During automatic discovery the native worker verifies the HTC status HID
port and report descriptor before requesting status. An already visible USB
tracker can be used without a local HID. With multiple headsets, `--hub PORT`
limits both interfaces to children of the specified USB hub. After streaming,
recovery checks the learned USB port and tracker serial. If the first session
used the HTC HID, its port and serial must also match before the worker sends
another status request. An unconfirmed settings write prevents automatic retry.

In the simulated recovery trial, SDK v1 and v2 retained their registrations,
received sequence 41, reported no data during removal, then received sequence
73 from the original tracker at its new USB address. A replacement at the
same port was rejected before subscription. Separate driver tests withheld
the USB device until the worker sent the status request and keepalive response.
Removing the HID during capture retired the frame and closed the USB channel.
SDK recovery comparison and
[paired HID and USB tests](../rust/crates/sranipal-runtime/src/eye_stream/driver/tests/usb/acquisition/wake.rs).

An isolated VRCFaceTracking module stayed loaded during removal. It marked all
eight monitored eye values unavailable after the 500 ms freshness window.
When the original tracker returned, the same module matched the new gaze
samples. A different tracker at the same port left those values unavailable.
Module recovery comparison.

### Hosted camera-based eye prediction

`./start-tracking --rust-eye-prediction` selects the eye cameras and a
Rust-owned model, image cache, and separate SDK v1/v2 expression histories.
The Python eye service supplies stereo images and gaze measurements, publishes
SDK frames and hosts VRCFaceTracking. The same image evaluation supplies
independently registered SDK clients. Starting a client while a frame is being
published can request the raw prediction without advancing either continuous
history twice. This mode can run alongside `--rust-facial`.

```sh
cargo build --manifest-path rust/Cargo.toml --release --locked -p sranipal-ffi
.venv/bin/python tools/headset_test.py --offline --rust-eye-prediction
```

An offline comparison used 144 generated stereo measurements, two simulated
connections to the same tracker, and independent bypass changes. Both compiled
SDK getters returned 124 samples with different, intermediate left and right
eyelid positions. The maximum prediction difference from Python was
0.00000066. All other compared SDK bytes matched. The isolated VRCFaceTracking
module preserved holds with either eye more open for 48 distinct gaze samples
(564 ms of source time) in each direction.
SDK and module comparison.
With wearable eyelid inputs held constant, three other stereo patterns drove a
left wink, reopening, a right wink and reopening in the isolated module. Each
wink lasted 24 distinct gaze samples. The closing side ranged from 0.00 to
0.10 while the other stayed at 1.00. Both reached 1.00 again after each wink.
Directional wink replay.
The underlying v1/v2 expression filters were previously compared directly
against 14,400 Windows instruction-level reference frames, including the
retained filter state. Original filter comparison.

A joint trial sent generated stereo eye images to this predictor and facial
camera images to the standalone Rust facial producer. One isolated
VRCFaceTracking module registered with the combined host. The same module
updates carried changing binocular gaze, asymmetric fractional eyelids and
changing jaw, mouth and cheek values matching the recent SDK samples. This
exercises the processing and consumer path selected by
`./start-tracking --rust-eye-prediction --rust-facial`.
Joint eye and facial replay.

The timing replay used changing stereo pairs at one pair per two gaze samples,
with both hosted predictors active. Each median below covers 192 measured
samples. The timer spans wearable decoding, prediction, SDK file publication
and hosted updates. It excludes stereo packet decoding, hardware I/O, client
polling and VR rendering.

| Median time per gaze sample | Python | Rust |
|---|---:|---:|
| New stereo image | 4.45 ms | 4.81 ms |
| Reused stereo image | 0.67 ms | 0.47 ms |

Reproduce with `OPENBLAS_NUM_THREADS=2 PYTHONPATH=src:tests .venv/bin/python tests/measure_rust_hosted_eye.py`.
Physical validation of this backend and its effect on VR frame timing remains
pending. Sample counts, 95th percentiles and run order.

### Shared SDK module lifecycle

`./start-tracking --rust-runtime-registry` selects the Rust registry for the
combined host. Direct host launches can select it with
`SRANIPAL_LINUX_RUNTIME_REGISTRY=rust`. Build the same `sranipal-ffi`
release library used for eye prediction. The SDK and VRCFaceTracking module
use the existing connection and frame formats.

Rust owns shared handles, module states, the processes using each module,
and links from the eye and facial cameras to their predictors. A second
process can start tracking on the same handles. When it releases them,
the first process can finish an eye read already in progress and continue
receiving new frames. Changes to module state or links still invalidate
an interrupted two-part read. The Python host checks device availability.
Hosted callback delivery can run in Rust as described below.

Offline checks cover two independent Linux SDK processes, both supplied
Windows SDK builds under Wine, and an isolated VRCFaceTracking module with
both Rust predictors. The module received binocular gaze, fractional eyelids
and changing facial shapes in the same updates. In a separate replay, a
second SDK process opened and released both tracking channels. VRCFaceTracking
received new gaze and facial values before, during and after that release. These checks use generated
sensor data. Headset acquisition, sustained performance and recovery with
this backend still need a physical trial.
State transitions and ownership
and SDK and application results.

### SDK callback delivery

`./start-tracking --rust-callbacks` selects Rust for callback delivery from
the hosted eye and facial cameras and their four predictors. A direct service
launch can set `SRANIPAL_LINUX_CALLBACKS=rust`. Use the same release build of
`sranipal-ffi` as for the module registry. The two options are independent.

Rust handles the subscriber handshake, frame layout, buffering and socket
writes. Connected readers share the framed image and prediction fields.
A new subscriber receives the latest publication. Each connected reader can
fall behind by up to 16 queued publications. If it falls further behind it
skips the displaced entries. A stopped module discards its queued output.
Destroying a module closes its existing subscribers. With no subscribers,
the host keeps a reference to the latest sensor snapshot for the next reader.

Both original Windows client builds compared the callback payload with their
synchronous field reads for all six modules. Both public eye SDK versions also
received eight consecutive camera events, including two with the same sequence
number and different timestamps. A slow facial subscriber was exercised
alongside a fast one in a separate socket test. In two ten-second runs with
opposite backend orders, each backend delivered all 5,400 expected packets
at approximately 120 Hz per eye stream and 60 Hz per facial stream. The
timings cover generated inputs and local subscribers. Headset acquisition
and inference latency still need measurement. Windows and Linux callback results.

For a producer that publishes SDK frame files, each Rust subscriber checks for
a fresh file every 8 ms. It compares publication time and file identity,
accepts the supported eye and lip layouts and drops frames older than 500 ms.
Either lip predictor can supply the facial camera image. When both publish
the same capture, a subscriber receives it once. Replacing the producer resets
this comparison and permits the capture sequence to start over.

Both supplied Windows clients compared all six file-backed callbacks with
their synchronous reads on the Python host and on the Rust callback path.
The Python test runs with the Rust build hidden, and a fresh-interpreter
regression checks that the default host never attempts to load the optional
library. With the same build hidden, the installed VRCFaceTracking module
matched all 1,964 joint updates from a Python replay. A separate model test
checked Python eye, lip v1 and lip v2 inference against their SDK frames.
File callback and Python compatibility verification.

### SDK polling

`./start-tracking --rust-host` selects the Rust registry, callback transport,
control codec and polling codec together. To select only the polling codec for a direct
host launch, set `SRANIPAL_LINUX_SDK_OUTPUTS=rust`. The codec handles
`ViveSR_GetMultiData` and `ViveSR_GetMultiDataSize`. Each successful reply
retains the requested field order, including repeats. Failure replies contain
the sequence number and signed SDK status. The host still selects the source
snapshot and applies device availability and read-continuity checks.

Each supplied Windows SDK build made 27 data queries and two size queries
in the existing runtime interoperability test. In a separate run the original
clients compared synchronous reads and callbacks across all six hosted modules.
The Linux tests exercised a 64-field request returning 20,480,000 bytes of
facial image data. This verifies data layout and delivery with generated
inputs. SDK and host polling results.

### SDK control requests

The Rust codec accepts every control request supported by the Linux master
port. Commands 1 and 2 register and destroy contexts. Commands 10 through 16
manage module handles, initialization, process ownership and links. Commands
19 through 21 carry properties and module information, including gaze
sensitivity, calibration handles and targets, and clock words. The host
dispatches these requests to the same tracking and calibration services used
by the Python codec. The Rust registry owns handles and links when selected.
Both the eye and facial host check the selected native library before opening
hardware. For a direct service launch, `SRANIPAL_LINUX_SDK_CONTROL=rust`
selects the control codec independently of frame polling and callbacks.

Both supplied Windows SDK/client pairs ran a 120-request session against
each codec with the same generated tracking inputs. Every reply matched in
length and SHA-256, including the complete preview payloads. A separate
17-request trace per Windows build matched all reply bytes through release,
destroy and context teardown. For example, a release before startup returned
1021 and destroying an already destroyed module returned 1011. Together the
two traces exercised all 14 master commands supported by the Linux host.
A Linux loopback test used three connections and two process IDs to verify that
releasing one owner's tracking modules leaves the other owner active.
SDK control verification.

### SDK connections and discovery

`./start-tracking --rust-host` selects native listeners for master requests,
liveness probes and callback subscribers. Rust exchanges the nanomsg handshake,
reads complete requests across partial socket reads, and echoes each request ID
with its reply. The master worker dispatches the decoded operation in Python.
Rust answers liveness probes directly and writes large master replies without
building another copy of the entire payload for the socket header.

Each listener admits up to 32 simultaneous peers. Closing the host wakes
blocked accepts, reads and writes. If a callback listener cannot start its
worker, the client receives port zero and can retry the module-info request
on its existing connection. The published `eye.ports` or `lip.ports`
record holds the two bound ports. The Linux SDK checks the record's file lock
to distinguish a running host from an old record left after process exit.
When a new host replaces the record, clients can discover the new host even
while the old one finishes serving existing connections.

In an offline comparison, both supplied Windows SDK builds received the same
137 master replies per build through the Python and Rust transports. All six
module callbacks matched their synchronous reads. The compiled Linux SDK
returned `-3` after the announcing process died and another host reused both
ports. It returned `0` when that host published a fresh record.

Median loopback round trips for a six-byte reply were 18 µs with Python and
20 µs with Rust. For a 320,000-byte preview the medians were 79 µs and 58 µs.
For a 2,560,000-byte reply they were 679 µs and 431 µs. The benchmark includes
the client's full payload comparison. Headset-to-avatar latency requires a
separate measurement.

For a direct host launch, `SRANIPAL_LINUX_SDK_TRANSPORT=rust` selects the
listener, connection I/O and port announcement independently of the codecs,
registry and callback implementation. The eye service also accepts
`--runtime-transport rust` with its runtime port options. Offline verification.

### Standalone SDK host

`sranipal-host` serves all six eye and facial SDK modules over loopback. It
publishes the locked `eye.ports` discovery record, manages clients and module
lifecycles, and serves synchronous getters and callbacks from fresh producer
frames. Releasing one client's modules preserves the other client's reads.
When a producer disappears and resumes publication, an initialized client can
read the new sequence on its existing handles.

| Launch mode | Command from the project directory |
|---|---|
| Serve independently started producers | `rust/target/release/sranipal-host` |
| Start the native wearable eye and facial producers | `rust/target/release/sranipal-host --live --assets "$ASSETS"` |
| Request stereo eyelids and facial tracking | `rust/target/release/sranipal-host --live --eye-images --assets "$ASSETS"` |
| Replay paired eye and facial recordings | `rust/target/release/sranipal-host --eye-replay EYE_RECORDING --facial-replay FACIAL_RECORDING --assets "$ASSETS"` |

Build with `cargo build --manifest-path rust/Cargo.toml --release --locked -p sranipal-runtime --bins`.
The native eye producer requires system `libsqlite3` with support for SQL
`RETURNING`. Its handle allocator shares the Python producer's SQLite counter
in the frame directory. The host finds its producer executables beside itself. It reports the listening
ports and supervised child PIDs at startup and reaps its children on shutdown.
The default live eye mode uses wearable measurements for gaze and blink state.
The optional stereo mode uses the image model after an accepted device
subscription. Native USB and image inference have been tested together in
simulation. Access on the physical tracker, sustained tracking and recovery
need hardware trials. [Standalone stereo eye acquisition](#standalone-stereo-eye-acquisition).

The Linux SDK negotiates a combined tracking-frame and optional preview read
with the standalone host. Original clients keep their standard polling and
callback interfaces. The separate preview-only Linux helpers still read local
frame files. VRCFaceTracking uses the combined reads. The rebuilt bridge also
runs with the default Python host and its existing local frame publications.
In the standalone replay,
VRCFaceTracking's frame directory contained only the discovery record.
The module received binocular gaze, fractional eyelids and changing facial
shapes through its connection to the host. Both original Windows SDK builds
also exercised lifecycle, polling and callback delivery against this host.
Offline results and tested binaries.

#### Eye camera controls

SDK clients share one logical eye camera. Its 18 gaze filters advance only on
inputs received while the camera is running. The continuous Linux reader keeps
its own history. Both acquisition modes use this behavior, including a tracker
that supplies wearable measurements without stereo images.

A new host starts at sensitivity 0.007 with smoothing disabled. A value in
`[0, 1)` enables smoothing and resets all 18 filters on every successful Set.
One and NaN bypass smoothing. Stop freezes the camera frame and filter history.
Start can expose that held frame immediately. Release and Initialize clear the
frame and retain the filters. Destroying and recreating the camera creates new
filters in bypass and retains the host's sensitivity value. The host restores
an existing SDK camera's setting when a replacement producer connects. Older
producers continue using their original shared sensitivity control.

The SDK camera also retains a frame during a quiet interval while the producer
owns the current frame inode. The kernel releases the inode lock when the
producer exits. A saved frame from a dead producer then returns SDK status 13.
Two Linux SDK clients rejected stale data after a forced producer exit, kept
their sensitivity setting, and received filtered frames when a replacement
connected. Both original Windows SDK builds read the same 18 filtered camera
components as Python at identical measured filter times. Starting a callback
subscription after a stationary restart delivered its first event on the next
input. The stopped camera frame was still available through polling.
Camera lifecycle comparison.

To repeat the comparison, set `PYTHONPATH=src:tests` and run
`tests/verify_windows_standalone_eye_scheduling.py --camera-worker` with the
two original SDK directories as positional arguments using the project Python
interpreter. Add `--wearable` for the camera without stereo images. Both modes
use the synthetic USB fixture and require Wine and the built standalone host.

`IsUserNeedCalibration` reads the measured vertical pupil positions from the
producer. Either pupil in the accepted range is enough to return false. When
both are outside it, the call returns true. An inconclusive measurement returns
13 and an absent producer returns 1023. A compiled SDK client verified its
output value survives both errors.

`SRanipal_UpdateTimeSync` schedules a clock sample on the device-owning thread.
In an end-to-end test the compiled SDK requested a sample through the standalone
host. The native acquisition loop issued an additional clock read on each
simulated USB transport, published 40 gaze frames in each trial and shut down
with a device acknowledgment. With a simulated sampler, both original Windows
SDK builds also returned the expected codes for success, exhausted retries,
a busy sampler, timeout and producer loss. The supervised live producer allows
up to 999 attempts while the caller is waiting. An independently started
`sranipal-eye` defaults to one
attempt and accepts `--time-sync-attempts N`. An event-file replay has no
clock sampler and reports 1023.

The host forwards calibration properties 4–12 to the device owner. In native
USB simulation the Linux SDK acquired a handle, set IPD, started and cleared
calibration, collected five reference targets, computed, stopped and released
the handle. In fresh Wine profiles the higher-level Windows
`EyeCalibration_Initial` returned 1025 before contacting the host. The original
`ViveSR_Client` camera-property calls reached the Rust host and received the
device results. An earlier trial used a Python producer behind the same host.
Native USB calibration and
Python producer comparison.

To repeat the native USB clock test, build the Linux SDK and Rust binaries,
then run this command from the project directory. It uses simulated USB devices.

```sh
PYTHONPATH=src:tests .venv/bin/python tests/test_standalone_usb_timesync.py --report
```

## Eye predictor controls in the standalone host

ViveSR Boolean parameter 0 switches the selected predictor to measured eyelid
input. Legacy (module 12) and v2 (module 14) have independent settings. A Linux
SDK client can use `SRanipalLinux_SetLegacyEyePredictionBypass` or
`SRanipalLinux_SetEyePredictionBypass_v2` with the existing standalone host.
The selector takes effect on newly processed camera frames. Both versions write
zero and the two measured openness values to slots 0–2 and retain the rest.
The original SDK reads its two eyelid values from slots 2 and 3.

The standalone stereo producer gives each SDK predictor its own numerical
history and two pending camera inputs. Initialization starts a fresh history.
A stopped predictor can still receive linked camera inputs. Start can process
the older of the last two inputs immediately, even if the camera has supplied
no new frame. Unlinking retains the last output. Reinitializing clears the
published output, and destroying the module retires its generation. The
continuous reader keeps a separate history. All three share image inference.

The producer publishes the camera and both SDK predictor snapshots in one
atomic file. A generation identifier on the ordinary eye frame pairs it with
that file across restarts. Each predictor retains its source sequence,
timestamp, preview and expression weights. The ordinary SDK getter combines
the current camera's gaze with the selected predictor's metadata and
expressions. Older producers keep their existing frame format and control path.

Both original Windows ViveSR client builds compared the native host with the
Python hosted modules using the same changing synthetic inputs. At camera
sequence 224, a late Start returned queued frame 223. During an unlink the
predictor retained its preview and stopped sending new callbacks as the
camera advanced. Each build passed 156 polling reads and 150 callback checks,
including comparisons of the 20,000 preview bytes. Four simulated USB trials
also delivered 1,440 continuous gaze frames apiece with both predictors active.
These trials cover the SDK predictor lifecycle. The eye camera has a separate
stop and restart comparison. Physical callback timing and sustained headset
operation remain open. Hosted predictor scheduling
and predictor control comparisons.

## Remaining stages and acceptance gates

| Stage | Work | Required evidence |
|---|---|---|
| 1: Numerical core | Lip/eye expressions, gaze filters, measurement records and timestamp arithmetic implemented; model preprocessing follows in stage 2 | Exact output/state comparisons, boundary/invalid input cases, lifecycle retention and independent streams |
| 2: Image inference | CPU preprocessing, operators, graph/weight loading, ownership, reusable buffers and standalone offline model CLI implemented; preserve both authorized original models | Matching model identity, preprocessing pixels, operator tensors and output vectors; real-image comparisons; bounded allocations; measured latency and CPU load |
| 3: Acquisition | The standalone host can start the native facial and wearable eye producers, including their reconnect logic. The eye producer implements HID wake-up, USB discovery, clock selection and wearable publication. Optional stereo acquisition now feeds the model when the tracker accepts the image subscription. Validate access on the physical device. | Recorded protocol replays and synthetic driver tests, then physical device startup/shutdown/reconnect trials |
| 4: Runtime and SDK | Native SDK hosting, callbacks, producer supervision, gaze sensitivity, pupil-based calibration status and requested time sync are integrated. Standalone eye predictor controls work with stereo acquisition and replay. The SDK eye predictors retain their own queued inputs across Stop/Start. The SDK eye camera owns its filter history and retained output in both acquisition modes. Sustained hardware validation remains open. | Multi-client release and recovery, original statuses and callbacks, VRCFaceTracking replay, sustained hardware and application trials |
| 5: Calibration and controls | The native USB producer executes SDK calibration commands and handles startup restore, profile changes and Stop-time restore. The Python presenter supplies targets. Verify physical fitting, target visibility, angular accuracy and persistence. | Source comparisons, transactional recovery, profile round trips, headset-visible targets and measured angular accuracy |
| 6: Standalone release | Rust entrypoints, packaging and service files, alongside the supported Python launch commands | Standalone Rust eye/facial stream without Python or vendor executable dependencies, sustained live tracking and performance regression checks, and Python launch regression coverage |

The migration must preserve existing interfaces or document a compatible
transition. Model weights may remain as authorized data. Original vendor
executables are optional development references only. Firmware already on the
headset is a separate component and is not replaced by this host rewrite.

Current parity gaps such as original worker timing, callback delivery under
load, physical calibration accuracy and power/reconnect behavior remain
tracked in [FEATURE-PARITY.md](FEATURE-PARITY.md). A faster numerical stage
alone is not evidence of higher frame rate or lower overall tracking latency.
