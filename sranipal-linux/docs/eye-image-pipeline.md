# Packed eye image to expression values

`EyeTracker` joins the recovered image preparation, private original Eye5
network and independent numerical postprocessor. It does not open a camera,
estimate gaze/pupils or publish SDK frames.

The caller supplies a uint8 grayscale packed image with recovered 200x100
layout, explicit signed-32-bit capture sequence/timestamp and actual left/right
gaze-origin validity booleans. The preprocess stage applies medianBlur5 before
ROI processing, splits the two 100x100 regions, resizes and normalizes to the
network tensor. Actual camera packing/orientation still requires validation.

The HTC camera callback copies 10,000 bytes from each of two image pointers;
its process path concatenates the first buffer followed by the second. The
source-checked instruction locations are in `evidence/eye-image-packing.json`.
`eye_images.LimitedImagePair` implements this packing for 100x100 buffers and
can feed `EyePipeline`. This does not establish which side each buffer depicts,
how the raw 200x200 stream becomes limited images, or how images are paired
with gaze measurements. No automatic timestamp match is assumed.

The 32-bit platform service's limited-image conversion requires an 8-bit,
200x200 region and samples every second row and column to make 100x100 bytes.
`limited_image_conversion.py` implements that operation with bounds checks;
100 synthetic buffers, including row padding and offsets, matched all one
million pixels produced by the isolated source loop. See
`evidence/limited-image-conversion-conformance.json`. The parsed fields are now
mapped into the 32-bit intermediate record, with all record bytes and blob data
matching the original converter on 100 synthetic packets. The service's
sequence gate also matches 1,000 isolated source cases. The source can pair
different frame IDs; the Python pair exposes both and reports `same_frame`
instead of claiming synchronization. Real capture, side labels and clock
correspondence remain unverified.

The 64-bit stream engine's wearable callback writes both the raw timestamp and
that timestamp plus its synchronization offset, followed by wearable wire
fields 15 and 14. The HTC camera uses the first of those two fields as its
frame value and divides the low 32 bits of the adjusted timestamp by 1000.
The engine applies the same offset to the limited-image callback timestamp.
`wearable_clock.py` reproduces the wearable header conversion and matches
1,000 isolated instruction cases; `htc_sample_from_wearable` composes it with
the provisional verbose adapter. The actual offset acquisition, cross-stream
frame-number equivalence, side labels and hardware behavior remain unverified.

The supplied 64-bit Tobii engine's limited-image subscription uses internal
selector 11, which its selector routine maps to stream ID 0x508.
`evidence/limited-image-stream.json` covers that backend only. The bundled
32-bit platform service instead routes PRP selector 11 through its limited-image
wrapper and callback to USB internal selector 14, which requests **0x50b**.
The former platform-service launcher incorrectly reused the other backend's
0x508 mapping; the headset rejected that subscription as unauthorized.
`tools/verify_platform_limited_subscription.py` now replays the actual platform
callback through the original wire builder in 24 cases, including both virtual
dispatch branches and rejected acknowledgments. See
`platform-limited-image-subscription.json`.
The platform-service launcher, authorization scope, live event pipeline and
recording/replay now support 0x50b. Earlier 0x508 recordings remain readable.
The corrected 0x50b path subsequently delivered 895 changing image pairs in
a physical 15-second trial. See camera/eyelid trial.

In the 32-bit service, 0x508 and 0x50b dispatch to the same parser. Its field decoder
matches 1,500 source-parser fields across 100 synthetic packets, including
region and LED lists; see `evidence/limited-image-event-conformance.json`.

Eye and facial CLI processes now apply the same default OpenBLAS policy before
NumPy loads: at most four available CPUs, preserving explicit user thread settings.
The eye parser itself imports NumPy, so setting the policy after parsing would
be too late. Eye diagnostics report `image_pipeline_frames`,
`mean_image_pipeline_ms` and `last_image_pipeline_ms`. These timings include
image preparation, model/postprocessing and publication; they exclude camera wait
and downstream application latency. A lower thread count is not a guarantee
that inference can keep up with every 120 Hz gaze event.

One camera pair can serve two consecutive wearable callbacks. `EyeTracker`
now caches only the raw CNN result for the immediately preceding byte-identical
packed image, with the same immutable model and unchanged preprocessing.
Every callback still runs the original numerical state updates and SDK projection
with its own measurement validity and timestamp. A 64-frame regression spanning
warmup, active expressions, validity changes, input mutation and model replacement
matched all raw/processed values, SDK bytes and 864 state bytes against uncached
processing. Custom evaluators, modified parameters/graphs and changed input bypass
or invalidate the cache. Diagnostics expose actual evaluator attempts and hits.
The repeat-image test measured four evaluator calls and 60 cache hits across
64 frames versus 64 uncached calls. This proves reduced repeated work;
hardware frame rate and CPU benefit still require a measurement after restart.

`prediction_diagnostics` adds bounded raw ranges, stage/branch counts and the
last raw result, measured validity and postprocessor thresholds. The optional
`--record-eye-predictions PATH` saves these numeric observations for every
prediction as private JSONL. The classifier distinguishes absence reset,
warmup, piecewise saturation/proportional/minimum mapping, bilateral wide coupling
and the low-openness guard. It observes the source-derived behavior without
changing its thresholds or inventing an intermediate tracking value.

The original parser also accepts repeated known field IDs and processes them
in order. The native collection converter applies successive assignments,
including preserving previously written bytes outside a shorter later list.
The Linux decoder and converter now reproduce this behavior. The updated
comparison covers 50 packets containing each known field twice, in addition
to 50 packets with unique fields; it matches all field values, intermediate
record bytes, and final image blobs. This is synthetic instruction-level
evidence, not validation of real camera traffic.
It preserves those numeric fields without inferring their semantic meaning,
eye side, pixel layout or image dimensions.

The same source parser skips unknown image field IDs through the generic
typed-value skipper at `0x419130`/`0x41ad90`. The Linux decoder now skips
unknown fields, including nested descriptors, instead of discarding following
known measurements. It omits unknown fields from its output and imposes a
256-field limit, a 64-level nesting limit and strict descriptor lengths.
`tools/verify_image_unknown_fields.py` compares 200 synthetic packets with
isolated original parser instructions; all consumed the same bytes and
preserved the following known field. See
`evidence/image-unknown-fields-conformance.json`. This does not establish
future field meanings or hardware compatibility.

Model files under `model/EyePrediction` must match the supplied 1.3.1.1 graph
and parameter hashes before parsing/inference. The identified model data are
installed separately as described in [model setup](../MODELS.md).

```python
from sranipal_linux.eye_tracker import EyeTracker

tracker = EyeTracker(extracted_sranipal_directory)
result = tracker.process_image(
    packed_image,
    frame_sequence=capture_sequence,
    timestamp_ms=capture_timestamp_ms,
    left_origin_valid=measured_left_origin_valid,
    right_origin_valid=measured_right_origin_valid,
)
```

One instance owns one sequential stream's filter/calibration state. Returned
`EyeExpressionResult` values are immutable tuples: five raw network values,
30 postprocessed internal values, supplied validity flags and capture metadata.
They are not `EyeWire` frames and must not be sent directly to the native shim.
SDK projection and measured gaze/pupil data must be joined separately. Internal
slots include implementation values and are not 30 interchangeable blendshapes.

Four boundary tests cover malformed network/validity input without state
advancement, separate streams and output ownership, wrong model rejection,
and the actual original model on a synthetic blank image through preprocessing
and postprocessing. These tests establish software wiring, not real camera
readout or equality of CNN outputs with the Windows inference engine.

## Optional synchronized SDK projection

`sranipal_linux.eye_sdk.project_expressions(result, measured_frame)` now copies
an existing `EyeDataV2` measurement frame and applies the expression assignments
observed in VRCFT's separate SRanipal SDK 1.3.2.0. Sequence/timestamp and both
origin-validity flags must match the expression input. All supplied gaze,
pupil, combined-eye and validity data remain byte-for-byte preserved; the
input frame is not mutated. No gaze or pupil values are generated here.

The original SDK sets byte zero to `processed[0] > 0`, despite the consumer
field name `no_user`. This assignment is preserved without reinterpreting
its semantics. Internal slots 2/3 map to openness, 4/5 to wide, 6/7 to squeeze
and 8/9 to frown. The projection does not set additional validity bits.

The original Python comparisons are recorded in
evidence/eye-sdk-projection-conformance.json.
The camera-based eye service can also select the Rust implementation for both
prediction and bypass with `SRANIPAL_LINUX_EYE_NUMERICS=rust`. The Rust field
assignments matched 500 synthetic cases for each of the two consumer SDK
builds. Native-getter and pipeline tests check synchronization, measurement
preservation and rollback after a rejected frame. [Rust projection evidence](RUST-MIGRATION.md#rust-eye-sdk-frame-projection)

## First measurement before the first image callback

By default (`--association htc-buffer`), the Linux eye service can publish the first
wearable gaze sample even when no stereo image has arrived. On a fresh module
load, HTC's two image planes occupy 20,000 zero-initialized bytes. After a
successful measurement getter, the original routine passes this storage to
the image constructor. The Linux path feeds those zero pixels to the expression
model, then uses the most recently received stereo pair for subsequent gaze
samples until a new pair arrives. Image callbacks alone do not publish a gaze
sample. When one Linux poll delivers several wearable callbacks, the HTC
buffer policy publishes only the newest successfully decoded measurement and
uses the image planes available at the end of that poll. A stereo update later
in the same poll can therefore supply the image for that measurement.

In the supplied Windows builds, the camera worker calls
`tobii_device_process_callbacks` at camera DLL RVA `0x93fc`. The engine drains
queued callbacks at engine RVAs `0x15bec0–0x15bed8`, then the camera worker
stages the most recent measurement once at camera RVAs `0x95db–0x971b`.
The Linux poll models one such dispatch. The Windows and Linux drivers can
deliver different groups of events in each poll. Single-event recordings do
not encode these boundaries. Original mailbox comparison

Publication diagnostics show an empty image-source list until the
first pair arrives, so consumers can distinguish initialization from capture.

`tools/verify_eye_image_policy.py` checks the zero-filled extent in the supplied
PE and executes the original getter-result branch for success and two failures.
The Linux regression covers first gaze, image arrival and reuse on two later
gaze samples through the expression pipeline and SDK image payload. Original
thread scheduling and the contents of the Windows buffer after a reconnect
within the same process remain unverified.

### Prediction history across device recovery

The source v1/v2 prediction modules allocate their numerical state in `Initial`
through `0x18000ee70` and `0x18000ef30`; the latter calls the state initializer
at `0x180010200`. V2 stores the object at configuration offset `0x98`, which
`Process` reuses for each frame. The camera's separate reconnect loop does not
recreate that prediction module. This supports retaining numerical history for
the lifetime of a running module; it is not an observation of a physical Windows
reconnect.

The Linux supervisor now lazily constructs one `EyePipeline` per run and reuses
it only along the existing identity-bound recovery path. It retains the v2
postprocessor state, previous outputs, independent v1 state after bypass modes
diverge, and bypass flags. Device handles, buffers and clock samples are new.
A 360-frame sequence of synthetic raw model vectors produced identical SDK
frames, auxiliary payloads and numerical state to an uninterrupted run across
six replacements, including both bypass modes and a period with both enabled.
This excludes physical image capture and original Windows reconnect scheduling.
See prediction recovery evidence.

### Tracking-improvement feedback

The live eye JSON and recorded HTC callback readouts expose the original
ordered `tracking_improvements` integers and the SDK enum labels in
`tracking_improvement_names`. Unknown codes retain their integer and have a
null label. For recorded wearable packets, `tracking_improvement_fields_complete`
reports whether fields 26 and 27 were both supplied. An empty list from a
partial packet cannot establish that the tracker reported no improvements.
These are tracker feedback codes, not a measurement of calibration accuracy.


The Linux VRCFaceTracking bridge reads v2 gaze and optional 200×100 preview
pixels through `SRanipalLinux_GetEyeFrameWithPreview`. Both outputs come from
one open frame file, including when two publications reuse their sequence and
timestamp. A gaze-only publication clears preview availability. In hosted
camera-only mode the same call uses the pre-expression camera measurements
and preserves the caller's expression fields, as the v2 polling getter does.

For a direct wearable-only publication, the public SDK's `GetEyeData` and
`GetEyeData_v2` update the camera measurements, sequence and timestamp. The
caller's no-user byte and v2 expressions survive. A camera-only callback
sets its no-user byte from the low bit of the two per-eye validity masks
ORed together and keeps the last v2 callback expressions. The legacy
`GetEyeDataAndImage` copies the available camera measurements and reports
`DATA_NOT_FOUND` for the unavailable predictor output. Its image, six
values and caller metadata survive that failure. The separate Linux
snapshot API flags unavailable expressions with `has_expression=0`.
