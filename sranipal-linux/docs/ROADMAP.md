# Project status and roadmap

Goal: Linux eye and lower-face tracking from Vive Pro Eye / relevant facial-tracker hardware, with compatibility for the VRCFaceTracking SRanipal API route.

Current priority is standalone SRanipal runtime feature parity and a direct
bridge to the VRCFaceTracking SRanipal module. Hardware testing and a
high-performance language rewrite remain later work; see `FEATURE-PARITY.md`.

## Completed and verified

| Task | Evidence / result |
|---|---|
|Extract supplied MSI without executing it|813/813 declared files, sizes and SHA-256; `evidence/installer-manifest.json`|
|Identify Windows components and model assets|Static PE inventory/import/export reports in `evidence/static-pe-triage.json`|
|Portable legacy TVM graph/parameter evaluator|Original pretrained local Eye5/Lip30 models return finite synthetic outputs|
|Reconstruct wrapper preprocessing|Both inputs: medianBlur5 on uint8 packed image → stereo ROI → cubic resize → float normalization; source-hashed machine-code findings in `native-models.md`|
|Offline reference eye packet parser|Fragmentation, framing modes, malformed packets and synthetic images tested; no USB traffic|
|Native SRanipal subset bridge|C11 Linux library, freshness checks, invalid/missing-frame behavior, pointer preservation|
|Managed module platform patch|Compiles with local VRCFaceTracking SDK/.NET10; patch applies cleanly|
|Actual managed ABI compatibility checks|Eye240/Lip256 and nested offsets match; P/Invoke missing-frame and teardown/reinit checks pass|
|Linux HTC HID control transport|Explicit verified device selection, observation and response modes; 16 mock-only control tests plus source packet-assembly verification, hardware unverified|
|HTC HID report codec|Original DLL CRC table/accumulator/nonce offsets verified; strict offline keepalive encoder implemented, no transmitted commands|
|Eye expression numerical postprocessing|Independent initializer/main/frown; all 30 outputs and 864 state bytes bit-exact across 5,600 synthetic frames; `evidence/eye-postprocess-conformance.json`|
|Lip-v2 numerical postprocessing|All60 output floats and numeric state bit-exact against isolated original instructions over4,540 synthetic frames|
|Packed eye-image expression pipeline|Private original model plus preprocessing and independent numerical stage; immutable internal results, four boundary/integration tests; `docs/eye-image-pipeline.md`|
|Packed lip-image software pipeline|Original identified model + preprocessing + postprocessing + SDK LipWire; synthetic pose reaches native getter|
|Eye SDK expression projection|Consumer SDK 1.3.2.0 assignments compared on 500 frames; preserves supplied measurements and requires matching metadata/validity; synthetic native getter verified|
|Tobii wearable payload decoder|Typed fixed-point inner format; 3,300 field values bit-exact against original service parser; unknown fields rejected|
|Calibration software boundaries|Eleven command serializers, response schemas/results, host lifecycle and opaque identity/checksum archive; 1,100 request and 200 response source comparisons|
|Inner service framing and subscription codecs|500 fragmented parser cases and 400 subscribe/unsubscribe source comparisons; explicit device status preserved|
|USB session plumbing|Request broker, explicit-mode envelope/link and Linux usbfs bulk backend; mocks and host UAPI ABI checks only|
|Full HTC measurement conversion and metadata|All 200 verbose bytes plus source timestamp/frame stores match 1,000 original-instruction cases each|
|HTC measurement mailbox|5,000 mixed callback/worker/consume operations match all slots, metadata and control state; concurrency/logging excluded|
|Standalone measurement readout|Regular-file service/USB/HTC callback captures to JSON lines; unknown clocks stay explicit|
|Public SDK inventory|25 exports identified, 23 names present in the native bridge with varying completeness; MSI/consumer code sections identical, projection checked against both|
|Regression suite|146 Python tests passed, including local proprietary model shape/finiteness tests|

## Partially investigated

- The nested Tobii platform service is now extracted and inventoried. An independent
  33-field inner wearable payload decoder matches 3,300 field values against
  the original parser. Field semantics, outer USB framing and live behavior remain open. See `tobii-platform-protocol.md`.

- Full Tobii runtime replacement remains the target; responsibilities and acceptance evidence are mapped in `tobii-replacement.md`.
- The eye expression numerical initializer, main state machine and frown processing are independently translated. All 30 outputs and 864 state bytes match isolated original instructions across 5,600 synthetic frames with all four origin-validity combinations. See `evidence/eye-postprocess-conformance.json`. Live image/model parity and tracking accuracy remain unverified. Consumer SDK projection is source-checked separately, using synthetic measured frames.
- Earlier helper and partial-main conformance reports remain supporting evidence, superseded for numerical-stage scope by the complete translation report.
- Lip-v2 numerical postprocessing is independently translated and instruction-compared; real image/model-runtime parity and accuracy remain unverified.
- Camera history/timing behavior outside the numerical expression kernel remains separate unfinished work.
- ReVision supplies a reference eye-device protocol and a separate headset HID keepalive. Its README still describes an initial Windows SRanipal initialization step; Linux cold-start is unverified.
- Connected-headset sysfs inventory sees HTC control and front multimedia camera interfaces. Reference Tobii eye device is absent in this agent view. No raw eye image was acquired.

## Blocking live hardware validation

1. **Agent device sandbox launch failure.** Device permissions were requested, but mounting directory metadata below character-device/USB nodes failed (`ENOTDIR`); broader `/dev` metadata access also failed. No device operations were run. Recover the host execution/device-access boundary before attempting a live backend; do not bypass the sandbox.
2. **Eye device not enumerated in current view.** From a regular host terminal, collect `lsusb`, relevant `lsusb -t` topology and read-only HID/sysfs descriptors. Use `python3 tools/host_probe.py --read-hid --output evidence/host-probe.json` from a regular host terminal (new output file required) for a bounded read-only diagnostic. Separate headset control, passthrough camera and Tobii eye device. Confirm any additional lower-face hardware independently.
3. **No complete live Tobii capture session exists in this prototype.** A Linux bulk backend and request/event link now exist with mock-only tests, but outer framing, negotiation/authentication and cold-start control remain unresolved. The HTC hidraw control transport is also hardware-unverified. See `runtime-session-and-calibration.md` and `hid-control-transport.md`.

## Remaining functional milestones

1. Establish eye-chip wake/keepalive and actual USB enumeration on the connected headset. Validate command semantics against source-bound disassembly and reference captures; no firmware flashing is needed for this milestone.
2. Acquire actual binocular images. Resolve the reference length-field ambiguity, framing, timestamp units, orientation, bit depth, cropping and left/right ordering. Keep original capture hashes.
3. Acquire and identify lower-face frames if a separate facial accessory is present. Existing Baballonia Linux VFT capture is a reference; its custom license must be considered before copying its implementation.
4. Validate CPU model numerical parity on identical packed images against an authorized Windows reference run. Synthetic finite outputs alone are insufficient.
5. Validate the translated eye and lip numerical stages on real image trajectories, validate the consumer SDK projection with real synchronized measurements and finish camera-history/timing policy, and implement gaze validity/calibration. Preserve missing data as invalid. Never derive invented gaze/pupil metadata from the expression CNN.
6. Implement or recover calibrated gaze/pupil/eye-openness acquisition. Tobii service behavior is a distinct boundary from the expression models.
7. Connect a real, validated SDK-frame producer to the native bridge. Exercise freshness/reconnect/failure behavior with actual hardware streams.
8. Load the patched SRanipal module in native Linux VRCFaceTracking and verify expressions, gaze conventions, restart/teardown, and application stability. Current checks test the actual managed ABI, not the complete running application.
9. Measure latency, sustained throughput, CPU cost and real-user accuracy. Only then package an installable experimental tracking runtime.

No installed VRCFaceTracking configuration was changed. The project remains active and incomplete; the available artifacts support an implementation foundation, not a claim of finished Linux SRanipal compatibility.
