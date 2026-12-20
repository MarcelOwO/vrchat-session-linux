# Original model wrapper investigation

Static inspection only. No supplied Windows executable or DLL was executed. These findings are machine-code observations from GNU objdump plus PE import/constant parsing, not REA decompiler Evidence.

## Artifact identities (SHA-256)

| File | SHA-256 |
| --- | --- |
| EyePredictionTVM.dll | `1c47d33b0188eb3d0451a20500d53cbec65d36b2f561061ee0ac64074aad3adc` |
| LipPredictionTVM.dll | `7a15e07f89631825d9deb749912a8257f46beba1887fa52b9d0990d1ed4c1132` |
| EyePredictionModule.dll | `3cb2946f09410441543b96e0d0c60cef413279d2781d8406d931c6bf06ff6d82` |
| LPredictionModule.dll | `efd0df3462d76824f4cea61c40fd727d9ba137b1f62eec2219183c3cccf68b1f` |

All virtual addresses below assume the PE preferred image base `0x180000000`; derive file offsets through PE section mappings.

## Preprocessing recovered

EyePredictionTVM CreateEyePrediction export at VA `0x1800010d0` creates an object with virtual table at `0x1800096c0`. Its entries include initialize `0x1800021c0` and predict `0x1800033f0`. Prediction first builds two writable 100x100 single-channel float matrices over the model input buffer (helper `0x180002e40`), advancing exactly `0x9c40` bytes per plane: 100*100*4.

The prediction helper `0x180002f80` takes a source `cv::Mat` and two caller-provided Rects. Its loop at `0x180003000` constructs two cropped Mat views; a two-element Mat vector is merged using imported `cv::merge` at `0x180003151`. It resizes that two-channel matrix to 100x100 at `0x1800031b4`, passing interpolation value 2 (`INTER_CUBIC`), fx=fy=0. At `0x180003257`, Mat::convertTo receives type 13 (`CV_32FC2`), alpha=1/255 (the exact double at RVA `0x9a20`), beta=0. At `0x18000328a`, imported `cv::split` writes the two float channels into the planar model tensor. No mean subtraction was found in this recovered preprocessing path. Output vector is copied from TVM output memory at `0x1800034ad` onward with length from this+8.

LipPredictionTVM uses the corresponding method at `0x180003410`. Its preprocessing calls cv::merge at `0x180003171`, cv::resize at `0x1800031d4` with 100x100 and interpolation=2, convertTo at `0x180003277` with type13/alpha1/255/beta0, and cv::split at `0x1800032aa`. Exact 1/255 double is at RVA `0x9a38`.

These are two **spatial crops**, not an observed temporal frame pair. Channel semantic left/right should still be checked against captured frames rather than assumed from image ordering.

## Caller ROIs

EyePredictionModule_v2 constructor (`0x18000d140`) creates a two-Rect vector and sets Rect0 `(x=0,y=0,width=100,height=100)` at `0x18000d22a..0x18000d271`; Rect1 `(100,0,100,100)` at `0x18000d276..0x18000d2c3`. Its data initializer `0x18000d2e0` sets width200 at `0x18000d302..d307` and height100 at `0x18000d30b..d315`. Thus this model consumes a 200x100 packed image at this interface, not necessarily the original camera sensor resolution. Process `0x18000dfc0` applies imported `cv::medianBlur` with kernel size5 at `0x18000e23d` (IAT `0x180016200`), preserving the source byte dtype, then calls prediction virtual slot+0x10 at `0x18000e2bc` with these Rects.

LipPredictionModule_v2 constructor `0x180006bc0` sets Rect0 `(0,0,400,400)` at `0x180006c86..0x180006c94` and Rect1 `(400,0,400,400)` at `0x180006c9b..0x180006cb2`. Data initializer `0x180006d80` stores packed width800/height400 at `0x180006d9b`. Process `0x180007d70` wraps the input buffer as a Mat and applies imported `cv::medianBlur` with kernel size5 at `0x180007e29` (IAT `0x18000a1f0`), preserving byte dtype, before predicting via virtual slot+0x10 at `0x180007e47`. The argument5 is the median kernel size, not a float conversion type. The TVM wrapper resizes the byte image, then converts to float and divides by255. The camera-to-packed-image preparation is a separate boundary that remains to be validated.

In the supplied `LCameraModule.dll`, Process VA35b4/35d6 loads rectangles
`(400,0,400,400)` and `(0,0,400,400)` respectively, and VA365c calls
`cv::hconcat` on them in that order when its mode byte is set. The alternate
path writes camera data directly to the destination. `lip_camera.py` implements
both with explicit caller-selected mode; `evidence/lip-camera-layout.json`
records the source hash and static instruction checks. Device pixel format and
the choice of mode for actual hardware remain unverified.

LCameraModule VA2b71..2b9e prefers VID:PID 0bb4:0321; it also accepts the
name `HTC Multimedia Camera`, and falls back to `USB Camera-OV580` at
VA2be0..2c0e. VA14cf installs a YUY2 subtype and VA170a..1711 requests 400 by
400. `lip_discovery.py` implements read-only candidate discovery and rejects
ambiguous selection. `lip_capture.py` experimentally requests the Linux YUYV
equivalent and rejects converted or unexpected frames; it is tested only with
mocked OpenCV and has no proven timeout bound on a blocking V4L2 read. This
does not verify device identity, frame contents or live capture behavior.

`lip_runtime.py` connects explicit capture, source-selected packing, inference,
and native frame publication in a synchronous lifecycle. Tests exercise a
mocked camera through the real local model and native getter. Frame timestamps
must be supplied by the caller, and a failed capture closes the runtime; any
previously published frame remains subject to the bridge's freshness timeout.

## Outputs are not yet API weights

LipPredictionModule_v2 Process calls postprocessor `0x180007390` at `0x180007eba` before copying the public output. The postprocessor compares raw network output[0] to exact double0.4 (`0x1800073b6..3c2`, constant RVA0xac10), increments consecutive-presence/absence counters, and gates processing around 25 frames (`0x1800073e0`, `0x18000752d`). With prolonged absence, it clears output and resets calibration baselines and maxima. With presence, it computes stateful neutral-baseline splits, copies selected raw values, normalizes by running maxima, and applies further tongue/lip heuristics. Examples: raw output1 is split about this+0x12c into two public values at `0x1800076ff..7745`; raw output5 and6 similarly split at `0x180007776..7812`. These operations establish that sending raw network outputs directly to public LipData_v2 is incorrect. The subsequent lip-v2 implementation and isolated instruction comparison now cover this numerical state machine and caller-visible60-value output; see `lip-postprocess.md`. This section records the initial static findings, not the emulator evidence.

EyePredictionModule_v2 Process similarly invokes a substantial postprocessor `0x18000f8a0` at `0x18000e424`, then a separate two-eye classification/filter routine `0x18000e6e0`. The latter quantizes each first public output using two thresholds and records a rotating 16-slot classification history, with timestamp-dependent evaluation. Public eye output is therefore also not a direct reinterpretation of the model tensor. Calibrated gaze vectors/pupil metadata must come from the Tobii path or separately validated recovery; running this expression CNN alone does not establish gaze tracking.

## Retained disassembly

`work/eye-tvm.asm`, `work/lip-tvm.asm`, `work/eye-module-process.asm`, `work/eye-postprocess.asm`, `work/lip-mapping.asm`. Regenerate with `objdump -d -M intel`; source files remain under `work/payload/SourceDir/SRanipal`.

## Verification still required

- Reproduce numerical output against Windows runtime for identical packed images; model graph/weight inference tests alone are insufficient.
- Check sensor image unpacking, orientation, exact eye channel order, and camera cold-start on connected hardware.
- Finish eye public expression weights/validity semantics and validate both paths on real images. Lip numerical postprocessing and its native SDK bridge are now tested as documented separately.
- Preserve unavailable gaze data as invalid rather than fabricating it from expression outputs.
