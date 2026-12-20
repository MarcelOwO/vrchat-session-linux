# Model inference evidence and limitations

The supplied MSI contains two legacy TVM model bundles: `model/EyePrediction/00-0000.params_opencl.{json,params,dll}` and `model/LPrediction/lip_opencl.{json,params,dll}`. The JSON graphs and float32 parameter archives are enough for a portable CPU evaluator. Windows model DLLs also contain readable OpenCL kernels; the runtime does not load them. The authorized original graphs and trained weights are bundled with this workspace.

## Implemented subset

`src/sranipal_linux/legacy_tvm.py` reads the legacy little-endian TVM NDArray-list format and evaluates the supplied graph operators with NumPy. Parsing rejects invalid magic, reserved fields, duplicate/empty names, unsupported dtype/device, invalid dimensions/byte counts, non-finite weights, truncation and trailing bytes. Parameter names/shapes must agree with the graph.

The opt-in Rust-owned evaluator (`SRANIPAL_LINUX_INFERENCE=rust-model`) now loads
and verifies the same graph/weights independently, runs every node and preprocesses
packed images using reusable buffers. Its standalone `sranipal-model` CLI needs
no Python or vendor executable. See [the migration plan](RUST-MIGRATION.md) for
selection, lifetime rules, measurements and current limits.

Both graphs have NCHW input `[1,2,100,100]`:

| Layer | Operation |
|---|---|
|1|Valid5x5 convolution,20 outputs; ReLU;2x2 maxpool|
|2|Valid5x5 convolution,48 outputs; ReLU;2x2 maxpool|
|3|Valid3x3 convolution,64 outputs; ReLU|
|4|Flatten25,600; dense500; flatten|
|5|Dense5 for eye or dense30 for lip; ReLU|

Eye parameters:10 tensors /12,855,785 float32 elements. Lip parameters:10 tensors /12,868,310 elements. The absence of a ReLU after dense500 follows the graph's `fuse_dense` function, distinct from final `fuse_dense_relu`.

These are **raw model outputs only**. The higher-level prediction modules contain additional stateful postprocessing. Lip-v2 and the eye numerical postprocessor have independent instruction comparisons; `LipTracker` and `EyePipeline` connect these stages to SDK-frame projection. Synthetic original-model comparisons and Python live tracking are documented separately;
Rust live-headset performance and optical accuracy remain unverified. This raw-model CLI returns raw outputs only.

## Comparison with selected original kernels

The eye and lip model DLLs contain identical source for two pooling, two
flattening and two dense OpenCL kernels. `tools/verify_original_opencl_kernels.py`
verifies the DLL, kernel, graph and parameter hashes, then compiles selected
kernel source into a temporary CPU-only development oracle. It serializes
barrier-free work-items and transforms each dense work-group into phases at
the original barriers. The runtime itself does not load this oracle or vendor
executable code. Launch sizes are inferred from the known tensor shapes.

Across 32 synthetic pooling/flattening cases, the resulting tensor values
match the NumPy operations. Twelve dense cases use the actual eye and lip
weights and synthetic inputs; their maximum observed absolute difference was
approximately 2.15e-6 under a 1e-4 absolute/relative tolerance. See
`evidence/model-kernel-conformance.json` and REA string evidence
`ev_9cfbd8443f83289f02c65b8cbf6fa4b728d81f7ea9f5f0bc388de8d29ac6626e`.
An additional CPU oracle executes the three hash-verified original convolution
sources with work-item fibers and preserves their work-group barriers. It
checks launch constants stored in both original DLLs. All six individual
layers (three each for eye and lip weights) matched synthetic-input NumPy
results within the same tolerance; their maximum observed absolute error was
approximately 4.53e-6. Combining all original kernel sources in graph order
also matched the full eye and lip outputs for zero and ramp tensors; the
largest observed final-output error was approximately 8.05e-7. See
`evidence/model-convolution-conformance.json` and
`tools/verify_model_convolutions.py`.

These comparisons use temporary development oracles and do not run an OpenCL
driver or the original Windows runtime. They do not verify original image
preprocessing, real camera images, device capture or headset tracking.

## Preprocessing

Static machine-code analysis of `EyePredictionTVM.dll` found a helper at VA`0x180002f80` that crops two caller-supplied `cv::Rect` ROIs, merges them into two channels, uses cubic resize to100x100, converts to float32 with scale1/255, and splits into NCHW planes. Its normalization constant is at RVA`0x9a20`; the lip wrapper has a corresponding constant at RVA`0x9a38`.

The analyzed v2 callers supply these rectangles:

|Layout|Input grayscale image|First ROI|Second ROI|
|---|---|---|---|
|eye|200x100|`(0,0,100,100)`|`(100,0,100,100)`|
|lip|800x400|`(0,0,400,400)`|`(400,0,400,400)`|

Both v2 caller paths first apply `cv::medianBlur(source,5)` to the packed uint8 image. The imported symbol and integer argument distinguish this operation from `convertTo`. The optional `--image ... --layout eye|lip` path applies that median filter before the crop/merge/resize/normalize transform with OpenCV. It requires uint8 grayscale images of exactly those dimensions. Camera packet decoding, image orientation and bit-for-bit agreement with the vendor's OpenCV3.1 implementation are unverified.

An independent reference models the packed-image median, stereo split, the
OpenCV 3.1 SSE cubic-resize and float-conversion paths, using the fixed 4:1
lip resize geometry. It matched all output float bits for 14 synthetic eye
and lip images, including edges, the seam between views, and random inputs;
see `tools/verify_preprocessing_reference.py` and
`evidence/preprocessing-reference.json`. The resize and scaling logic are
based on the OpenCV 3.1 [resize source](https://github.com/opencv/opencv/blob/3.1.0/modules/imgproc/src/imgwarp.cpp)
and [conversion source](https://github.com/opencv/opencv/blob/3.1.0/modules/core/src/convert.cpp).
The Windows DLL comparison executes `opencv_world310.dll` from the 1.3.1.1
installer under x64 Wine. The harness calls its public C entry points for
median filtering, channel merge, cubic resize, scaling to float and channel
split. The Linux preprocessing output matched all 280,000 float bit patterns
across the same 14 synthetic images. The report records the DLL identity,
input hashes and reference tensor hashes. This covers the reconstructed
CPU preprocessing sequence. The vendor predictor's scheduling, backend
selection on the headset host and real camera inputs still need validation.

To reproduce with Wine and `winegcc` available:

```bash
.venv/bin/python tools/verify_windows_preprocessing.py /path/to/opencv_world310.dll --output /tmp/windows-preprocessing.json
```

## Run and validate

From the project directory after installing the package and optional image dependency:

```bash
python -m sranipal_linux.legacy_tvm \
  --graph /path/to/extracted/model/EyePrediction/00-0000.params_opencl.json \
  --params /path/to/extracted/model/EyePrediction/00-0000.params_opencl.params \
  --synthetic zeros
```

Alternatives are `--input prepared.npy` (float32 NCHW, pickle disabled) or `--image captured.png --layout eye`. Use the lip graph and parameters with `--layout lip`.

Twelve inference/preprocessing tests passed: parser roundtrip and malformed/truncated/non-finite inputs; convolution against an independent scalar reference; pooling locations; stereo channel order, normalization and median-filter suppression of isolated impulses; wrong image-type rejection; and real model shape, finiteness and input sensitivity. Both models produced finite outputs for zero/ramp synthetic inputs. Single-run inference was approximately31ms/model with2 BLAS threads on the development host, excluding loading. This is not a sustained tracking benchmark. Vendor numerical parity and real tracking accuracy remain unverified.

## Other static payload findings

PE-file import/export and string observations below came from ordinary execution-free parsing, not REA. They identify investigation targets but do not establish observed runtime behavior.

- The eye hardware plugin imports Tobii wearable data/image subscriptions, calibration, callback pumping, reconnection and lens-configuration APIs. Its recognizably named C++ exports make useful decompilation anchors.
- `libEChipConnection.dll` imports HID GetFeature/SetFeature and SetupAPI enumeration. Its `EnableEyeFeature` export is at RVA`0x9810`; `SendEyeStatus` is at`0x97f0`. Model inference alone does not replace this initialization or the Tobii service.
- `LCameraModule.dll` has camera-name strings `HTC Multimedia Camera` and `USB Camera-OV580`, and strings `vid_0bb4`, `vid_05a9`, `pid_0321`, `pid_0581`. Pairing and acceptance logic need code evidence.
- Runtime/API modules import nanomsg and contain `tcp://127.0.0.1:`. Configuration gives master/alive ports1000/1001. The actual wire protocol is unverified.
- The nested `DriverInstaller.msi` File table declares `platform_runtime_VR4U2P2_service.exe`, version1.16.36.0, size4,010,344B. The table alone does not describe all service or kernel-driver behavior.

## Format references

- [Apache TVM NDArray serialization](https://apache.googlesource.com/tvm/+/refs/heads/v0.13.0/include/tvm/runtime/ndarray.h)
- [Apache TVM parameter-list framing](https://apache.googlesource.com/tvm/+/fb43fc85774b4d1e65a8ce7451fb09d00e648c45/src/runtime/graph_executor/graph_executor.cc)

The optional --eye-postprocessor argument to verify_model_convolutions.py
extends the graph comparison through the EyePipeline SDK projection. With
EyePredictionModule.dll as that argument, 320 sequential frames from five
distinct synthetic packed stereo images exercised warmup, sustained tracking,
and changing validity. Against the reference preprocessing model, original
kernel sources and emulated original postprocessor, maximum absolute error
was 4.77e-7 across the five raw outputs and 3.58e-7 across the eight
SDK openness and expression fields. Both frown fields stayed constant on
this sequence. The comparison supplies gaze validity externally and does
not measure optical gaze accuracy or GPU driver behavior.

The optional `--lip-postprocessor LPredictionModule.dll` comparison starts
from 400×800 grayscale captures and reads both records from `LipTrackerDual`.
Four synthetic images are presented in both half orders for 48 consecutive
frames each. This exercises the original sustained-detection warmup as well
as transitions across the detection threshold. Across 384 frames, all 27 v1
and 60 v2 weights were compared with the isolated original postprocessors
fed by the reference preprocessing and shipped model kernels. The maximum
absolute differences were 1.67e-06 (v1)
and 1.67e-06 (v2). Respectively,
16 and 16 slots varied by more than 0.0001. The complete slot lists
and input hashes are in `evidence/model-convolution-conformance.json`.
Frame numbers and timestamps were supplied to the pipeline. Real-camera
timing, expression accuracy and Windows GPU execution remain unverified.

### Facial CPU processing time

The legacy file places the 500 × 25600 dense weights at an unaligned byte
offset. Loading each parameter into its own immutable byte buffer gives NumPy
aligned float32 inputs to the dense multiply. On this machine a paired run of
100 synthetic 400 × 800 frames after ten warm-up frames measured 26.3 ms
median with the old loader and 9.2 ms with the new loader (two OpenBLAS
threads). The 95th percentiles were 29.0 and 11.3 ms. These times include
preprocessing, model inference, and both SDK postprocessors. A separate run
under the default thread configuration measured 17.0 ms median. Camera
capture, frame publication and desktop scheduling were outside the benchmark.

The evaluator now validates immutable weights once when loading the model.
It still checks every input, computed layer and caller-replaced parameter.
Against commit `5f78091`, alternating the two implementations on the same
synthetic frames reduced median dual-lip processing time from 7.70 to
4.60 ms and the 95th percentile from 8.26 to 4.92 ms. Eye expression
processing fell from 7.53 to 4.30 ms at the median. Each model had six
warm-up pairs and 120 measured pairs with two OpenBLAS threads. All eye
results and both facial SDK records were identical within each pair. These
times exclude acquisition and publication. The independent original-kernel
and postprocessor checks also reproduced the prior 320-frame eye and
384-frame lip conformance results.

A 60 Hz paced test now exercises both SDK versions with full previews and a latest-frame camera queue. On an i9-13900K, the inherited 32-thread OpenBLAS setting published 545 and 509 of 600 frames in two runs. The facial service’s four-thread default published all 600 in each run. The 95th percentile from scheduled camera time to the last SDK publication was 7.70–8.04 ms with four threads and 35.04–38.64 ms with the inherited setting. Four threads are a measured default for this workload. Actual frame delivery still depends on the host and camera.

Run `tools/measure_facial_cadence.py --blas inherited` and `--blas service` in separate Python processes to repeat the comparison. The test alternates four generated images every 30 camera slots. A separate 384-frame comparison using both packing modes checked all 87 lip weights against the original numerical pipeline at the service setting. Maximum absolute error was 1.44e-6 or less for both SDK versions. Cadence measurements and comparison details

### Shared inference and independent histories

`EyeTracker.process_raw` accepts the five model outputs and explicit per-eye
origin validity. `EyePipeline.process_raw_with_result` projects them with the
supplied camera measurement. `LipTracker`, `LipTrackerV1` and `LipTrackerDual`
accept the thirty lip-model outputs through `process_raw`. These methods
snapshot and validate the raw vector and advance only their instance's history;
they perform no inference or device I/O. Existing image methods use the same
processing path and retain metadata validation and rollback after a rejected
frame. Prediction bypass can omit the raw eye vector.

The hosted eye engine now reuses this raw result while owning separate camera
filters and independent v1/v2 numerical histories. Its two-input queues retain
pending samples across Stop and use a documented serial delivery policy.
Facial hosted modules also own independent v1/v2 histories and a camera counter.
The producer packs and evaluates each capture once, then shares immutable raw
values and pixels. A local event socket carries those matching inputs to the
combined host; standalone facial hosts attach directly. Neither SDK reads nor
callbacks advance numerical history. See the
source constraints and remaining work in the ownership plan.

### Optional Rust numerical backend

`SRANIPAL_LINUX_INFERENCE=rust` selects independently implemented Rust image
preprocessing, convolution, max-pooling, dense and ReLU operations. The existing
graph/parameter reader, graph traversal and flatten views remain Python. Both
authorized original models are unchanged. The adapter preserves input and
parameter validation, independent postprocessing histories and repeated-eye-image
cache behavior; it never silently substitutes Python after a Rust error.

Rust comparison evidence includes
bit-exact Windows preprocessing, layer/full-model comparisons and original eye
and lip postprocessor sequences. Isolated timing
shows that this first Rust inference implementation is slower than the current
Python/BLAS pipeline. It remains experimental and opt-in. The migration plan
records the [remaining Rust work and validation gates](RUST-MIGRATION.md).
