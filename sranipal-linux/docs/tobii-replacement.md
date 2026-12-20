# Linux eye runtime replacement

The target is a native Linux host runtime with the Windows SRanipal features,
using the authorized model data and no original HTC/Tobii host executable
binaries. VRCFaceTracking integration is in scope; a Rust rewrite remains
later work. [FEATURE-PARITY.md](FEATURE-PARITY.md) is the current checklist.

The Vive Pro Eye now supplies wearable gaze, pupil measurements and changing
stereo images to the Linux USB implementation. The independent Eye5 inference
and source-derived numerical stage turn those images into eyelid expressions.
The installed Linux SRanipal module receives eye and facial data, and the user
has confirmed gaze, mouth and gradual eyelids in VRChat. See the
camera trial and
live confirmation.

The tracker firmware supplies its measured gaze and pupil fields; our host
code decodes/converts them and implements transport, synchronization, host
calibration control, expression inference and consumer interfaces. This project
does not replace headset firmware. The expression model's five outputs are
never relabeled as gaze or pupil measurements.

The numerical implementation matches all 30 output floats and all 864 state
bytes over 5,600 synthetic frames against isolated original instructions.
That comparison and live changing output do not establish matching physical
accuracy. Remaining acceptance work includes calibration and persistence on
the headset, eye-side/coordinate verification, gesture fidelity, timing,
power-cycle startup, physical reconnect and comparisons against Windows with
the same headset fit and targets. Runtime status and API/lifecycle behavior
also need the remaining source and consumer checks in the parity matrix.

## Historical numerical work log

The entries below preserve the incremental reference comparisons. Statements
about untranslated stages describe that entry's boundary; the complete current
numerical milestone is summarized above. These synthetic checks used original
instructions only as development references, never as runtime dependencies.

`src/sranipal_linux/eye_filters.py` independently translates the scalar
initializer/update at EyePredictionModule RVAs `10d00` and `10da0`, including
the initialize-once flag and per-operation float32 rounding. Comparison with
isolated original instructions covers five recovered parameter profiles,
5,000 synthetic updates, all 32 state bytes and returned float bits.
See `evidence/eye-scalar-filter-conformance.json` and the reproducible verifier
`tools/verify_eye_filters.py`. This verifies the primitive, not the complete
eye postprocessor or tracking quality.

`src/sranipal_linux/eye_postprocess.py` now independently implements the
presence gate and associated absence reset at RVA `12430`. Verification
covers 1,000 cases with all four origin-validity flag combinations, values
on either side of the float32 threshold, and randomized whole-state canaries.
Both outputs and all 864 state bytes match the original instructions exactly;
123 cases exercised the absence-reset branch. See
`evidence/eye-presence-conformance.json` and `tools/verify_eye_presence.py`.
The helper intentionally requires explicit origin-validity flags from the
eventual tracking source; these are not synthesized from CNN outputs.

The same module now translates the sustained-absence reset at RVA `126d0`
and adaptive per-eye peak baseline at RVA `128a0`. The original main loop
calls the latter for indices 0 and 1; the translation restricts indices to
that observed range. The verifier additionally compares 1,000 reset cases
(including randomized reset parameters and state canaries) and 2,000
successive baseline updates across both eyes. All 864 state bytes match
the original instructions after every call. These remain helper-level checks;
the timing/counter logic deciding when they execute is not yet translated.

The peak update at RVA `12a20` is translated too, preserving the original
signed frame-counter comparison and its float64 addition of 0.1 during
warmup. `tools/verify_eye_helper_integration.py` substitutes four independent
helpers (presence, sustained absence, peak baseline, peak update) into the
isolated original main routine. Over 1,200 synthetic frames crossing warmup
and long absence intervals, all 30 output floats and all 864 state bytes
remain bit-identical after every frame. Call counts are recorded in
`evidence/eye-helper-integration.json` so an unexercised helper cannot silently
pass. This integration test still uses original instructions for the rest
of the routine and is not a deployable Linux implementation.

The integration verifier now substitutes a fifth helper: invalid-origin
baseline adaptation at RVA `12b70`. The original caller invokes it only when
that eye's gaze-origin validity flag is false, with interval 25 and tolerance
0.05. It increments a per-eye signed counter and adapts only after the counter
exceeds the interval. Counter wraparound, two noise profiles and an extra
right-eye covariance increment are retained. Direct comparison covers 480
cases across both eyes, threshold counter values, signed overflow and both
noise profiles; every state byte matches. See
`evidence/eye-origin-baseline-conformance.json`. The updated integration
evidence reports five substituted helpers and 1,159 calls to this helper
within the 1,200-frame trajectory, still with bit-exact complete outputs/state.
This processes expression baselines; it does not estimate a missing gaze origin.

Openness/wide mapping at RVA `12ea0` and bilateral wide coupling at RVA
`13030` are independently translated. Mapping preserves the separate raw
measurement, piecewise minimum/baseline ranges, scalar smoothing and upper
clamp. Coupling copies the stronger wide expression to the other eye only
under the original bilateral openness conditions. Direct verification covers
1,000 mapping cases and 1,000 coupling cases, including either stronger eye
and equal strengths; output and state bytes match exactly. See
`evidence/eye-wide-conformance.json`. The integration oracle now substitutes
seven helpers and retains complete output/state identity over 1,200 frames.
Squeeze/frown processing and the main state-machine translation remain open.

The per-eye expression reset at RVA `111e0`, called by the frown routine,
is now independently translated. It resets two per-eye scalar filters and
their calibration values while retaining the original untouched gain/padding
bytes. Direct verification covers 500 cases with randomized state and reset
parameters across both eye selectors. The full-routine integration now uses
eight substituted helpers, including 432 calls to this reset, with complete
output/state equality. The frown routine itself remains an original-instruction
reference in that test; translating its reset helper does not establish that
the complete frown algorithm is implemented.

The main-routine prefix through the expression-processing gate is translated
as `begin_eye_frame`. It allocates fresh internal outputs, applies presence,
updates the original signed counters and invokes prolonged-absence reset.
Expression processing is permitted only when the present-frame counter is
greater than 20; the transition frame from absence does not increment it.
The absence counter increments only if the preceding state byte equals 1,
and resets only after its value exceeds 5. A bounded oracle stops at either
the original expression-entry address (`fb0d`) or early-exit cleanup (`101d0`).
Over 2,000 synthetic frames, every output/state byte and all gate decisions
match; 1,254 frames reach expression entry. See
`evidence/eye-frame-gate-conformance.json` and
`tools/verify_eye_frame_gate.py`. This is a partial stage: its fresh outputs
must not be published as completed eye tracking frames.

`process_before_frown` now translates the rest of the main routine up to
`10169`: raw openness selection, calibration scheduling every 16 eligible
frames, the 200-frame peak-update condition, invalid-origin baselines,
openness/wide mapping/coupling, and low-openness counters. Stage comparison
across 2,000 synthetic frames matches all state/output bytes; see
`evidence/eye-prefrown-conformance.json`. The low-openness comparison uses
the source's double-precision 0.05 constant, not the unrelated 0.2 caller
argument.

A stronger feedback test combines this independent main-stage translation
with only the original frown routine as a verification oracle. Across 1,600
frames, including 809 frown calls, all 30 final outputs and all 864 state
bytes match the complete original routine on every frame. This includes
frown state feeding back into subsequent translated main processing. See
`evidence/eye-main-translation-conformance.json` and
`tools/verify_eye_main_translation.py`. The initializer and frown routine are
still original-instruction references in this test, so no complete portable
postprocessor or finished tracking backend is claimed.

The initializer is now independently implemented as `initialize_eye_state`.
It reconstructs the scalar-filter parameters, adaptive covariance/noise
arrays, counters and flags from the source stores and helper calls; it does
not load a vendor DLL or embed a dumped state blob. Verification compares
the fresh zero-backed state and 100 randomized canary buffers against the
original initializer, covering all 864 bytes and untouched padding. The
main-plus-reference-frown test now starts from this independent state and
still matches 1,600 complete reference frames. Only frown remains an original
instruction dependency in that numerical trajectory test; live device and
gaze functionality are separate outstanding requirements.

The frown baseline adapter at RVA `10ee0` is now independent too. It preserves
the source's unusual counter condition: adaptation occurs only while the
incremented signed counter is at most the supplied interval, and the helper
does not reset that counter. Both noise branches, the additional right-eye
covariance update, signed overflow and untouched state bytes match in 480
direct cases; see `evidence/eye-frown-baseline-conformance.json`.
`tools/verify_eye_origin_baseline.py --kind frown` reproduces this check.
The full-routine helper substitution test now includes nine translated
helpers. The rest of the frown routine is still pending translation.
