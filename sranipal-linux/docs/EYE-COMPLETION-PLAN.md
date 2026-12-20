# Eye runtime completion plan

Goal: a standalone Linux SRanipal replacement with feature parity for eye and
separate facial tracking, using our host code and the authorized model data.
This document tracks the eye pipeline; face parity is tracked in
FEATURE-PARITY.md. Direct SRanipal-module integration with VRCFaceTracking is
also in scope; a Rust rewrite remains later work. Never call a synthetic result
live tracking.

Each point is complete only when its implementation and verification criteria
are met. Physical trials have demonstrated wearable gaze and pupils near
120 Hz, changing stereo eye images near 60 Hz, facial expressions near 60 Hz,
and eye/facial delivery to the VRCFaceTracking module. After the platform-service
image request was corrected from 0x508 to 0x50b, fractional eyelid values reached
the module; the user subsequently confirmed gradual avatar eyelids with improved
VR performance. The first bounded camera trial still failed its 500 ms held
partial-closure criterion, so this subjective confirmation does not retroactively
pass that gate. Accuracy, side identity, gesture fidelity, calibration and
physical lifecycle checks remain open. The [parity matrix](FEATURE-PARITY.md)
links the current evidence and acceptance gaps.

1. **Inventory and compatibility.** Enumerate installer and SDK exports,
   device interfaces, supported firmware/protocols and exact ABI layouts;
   identify behavior of each required entry point and version differences.
   Done when each applicable export has source evidence, implementation and
   ABI/error tests. Current: 25 exports inventoried, 25 native symbols present;
   several remain partial or experimental.
2. **Discovery and identity.** Discover the HTC control interface and Tobii
   USB interface, correlate their physical topology/serials, check firmware,
   capabilities and access errors. Done when ambiguous devices are rejected,
   mock sysfs tests pass and identity is confirmed on the connected headset.
3. **Cold startup and ownership.** Reconstruct HID wake, keepalive, USB control
   transfers, authorization prerequisites, initialization and cleanup. Guard
   unknown/reset-like requests behind an explicit supported profile. Done when
   a clean Linux boot can start and stop without Windows or vendor binaries and
   disconnect, timeout and restart behavior has been tested on hardware.
4. **Protocol and streams.** Resolve outer framing and response types against
   original instructions and captures. Complete protocol negotiation, unit info,
   challenge/authorization, feature lock, subscriptions, unsubscribe and error
   recovery. Done when source/capture conformance and reconnect tests pass and
   both image and wearable streams run on supported firmware.
5. **Image acquisition.** Decode image formats, dimensions, region layout,
   laterality and orientation; recover the original 100x100-per-eye packing
   and image history. Done when matched recordings and hardware images show
   source-consistent pixels and losses/reordering are handled without fabrication.
6. **Eye measurements.** Reconcile 32-bit platform callback and 64-bit HTC
   views, per-eye and combined gaze, validity, units, pupil and convergence.
   Done when source comparisons cover all fields and live values match a
   synchronized Windows reference over representative movements and blinks.
7. **Timing and association.** Recover frame identifiers, timestamp widths,
   units, wrap and device/host conversion; associate measurements and images
   with bounded buffers and documented stale/drop rules. Done when recorded
   edge cases and device comparison establish association and latency.
8. **Expression inference.** Confirm packing/preprocessing and CPU model output
   against the original runtime on identical real frames, preserve sequential
   filter history, and project gaze plus expressions to SDK output. Done when
   matched trajectories satisfy documented numerical tolerances and no vendor
   executable is required.
9. **Calibration and configuration.** Integrate start, point collection,
   discard, compute, result, apply, clear, persistence, IPD/lens configuration,
   error and quality feedback into a usable workflow. Done when state transitions
   and recovery are tested offline and calibrated hardware accuracy is measured.
10. **Runtime service and SDK.** Assemble discovery, session, streams,
    processing, calibration, callbacks, APIs, status, time synchronization,
    shutdown and reconnect. Implement remaining applicable exports rather than
    success stubs. Done when ABI, lifecycle, concurrency, missing data and
    end-to-end consumer tests pass without original executable binaries.
11. **Diagnostics and distribution.** Provide a standalone readout, status and
    device errors, reproducible build/install, dependency/license notices and
    configuration. Done when a clean Linux installation runs the runtime and
    reproduces test results with only the authorized graph and weight data.
12. **Acceptance.** Test a clean boot, calibration, eye movements/blinks,
    both-eye validity, reconnect, sustained throughput, latency and accuracy
    against the same headset under Windows. Record firmware, test conditions and
    limitations. Feature parity is complete only after all applicable gates pass.

## Work log

- Points 4, 5, 8 and 10. The wearable stream now reaches the hosted SDK
  and the patched SRanipal module. The module reads measured gaze, pupil
  diameter and openness, marks image-based expressions unavailable and
  reports no preview. The VRCFaceTracking 6.0 module process completed the
  real-headset trial, including teardown. Native polling and callback
  coverage and facial coexistence were separately exercised with simulated
  frames. Physical module trial

- Points 2, 4, 5 and 8. The first successful physical wearable trial delivered
  fields 1–33 and synchronized using the ctrl1 clock. The tracker reported
  valid openness in both eyes for all 1,797 sampled frames, and the endpoint
  had zero poll timeouts. Wearable-only hardware trial

- Points 9 and 10. Reproduced the Windows calibration running hint and finish
  board, including the separate visual success flag and signed SDK return
  value. The wearer can cancel automatic collection by opening the dashboard.
  Linux waits for an in-flight response before sending stop and keeps its
  handle if the outcome is unknown. Read-only snapshot failures leave tracker
  mode intact. The new SteamVR dashboard can launch calibration, report the
  last success, and exercise measured gaze. The shipped dashboard scene and
  managed gaze code now provide the reference geometry for its nine selectable
  dots. A separate wearable-only test presents five fixation targets and measures
  per-eye and combined angular error without changing the calibration profile.
  Physical dashboard alignment and calibrated accuracy on Linux and Windows
  still require paired headset runs.

- Points 2–4 and 9. Platform startup records the negotiated version and reads
  public properties and tracker state. The hosted service enumerates stream
  types. Nine control gates were compared against Windows over all advertised
  protocols. USB notifications now reach calibration, pause and frequency
  handling under the original N message type. Live user calibration and
  validation against known gaze targets remain outstanding.

- Points 4, 8 and 10. Connected the two predictors' periodic SetEyeStatus
  calls to a port- and serial-checked HTC interface. Matched both native
  caller schedules over 616 frames and checked this headset's cached report
  descriptor. Physical report delivery and device effects require live frames.

- Points 3–4. The first eye acquisition trial reached a four-byte, tag-2
  response and exited with zero frames. Corrected negotiation and challenge
  decoding against the Windows dispatcher, plus the enabled-eye and calibration
  result paths that used the same internal schema. An on-device retry is needed
  to establish subscriptions and tracking.

- Point 9, 2026-11-13. Implemented ordered advanced gaze-mode discovery, selection
  and acknowledged per-tracker rate storage. Hosted startup restores an available
  saved rate before subscribing. The Windows request builders, response decoder
  and mode-selection loop matched 85 reference cases. Device-advertised rates,
  actual cadence and the effect of a mode change on gaze still require hardware.

- Points 1 and 10: independently implemented the original runtime-connection
  policy behind a context-backend interface. The two SDK builds match 2,400
  comparisons of original returns, flags, dependency calls and arguments; the
  client context-presence predicate matches another 1,006 cases. Actual IPC
  creation and lifecycle are still missing, so the native export remains absent
  and no runtime connection or module initialization is claimed from this work.
- Point 10: recovered and independently serialized the original host IPC
  header and context-registration packet. Header construction matches 1,000
  original helper cases; 16-bit sequence arithmetic matches 1,006 cases.
  Request/reply correlation, nanomsg transport, alive signaling, runtime launch
  and module lifecycle remain open. This IPC is distinct from device USB.
- Point 9: added original device-to-platform-to-HTC error mappings for 2D
  collection and 2D/3D discard. The original three handler status paths match
  3,105 cases with only diagnostics mocked; nine covered commands are checked
  over 1,035 raw statuses. Workflow and lens-maintenance updates expose known
  errors through the console. Local preconditions and physical behavior remain
  open. Calibration tracker-state reads now reject replaced transaction results
  rather than reporting another request's state as their own.
- Points 4 and 10: the opt-in local control interface now exposes the recovered
  tracker-state query and original named power-save, paused and calibration
  value/presence getters. Missing values remain unknown; field 7 retains its
  unassigned numeric label. Correlated responses, malformed state, timeouts and
  replaced results have simulated coverage. It does not reconcile calibration
  or establish physical freshness. Slow writes no longer hold the local result
  lock; close during submission remains uncertain and cannot reopen the server.
- Point 9: the service serializes calibration maintenance against its direct
  point workflow, including the interval between a device acknowledgment and
  consumption of the reply. Previously retained maintenance handles are
  rechecked on each send. Offline tests exercise handoff and stale references;
  this does not establish the device's calibration semantics.
- Point 9: the presenter-driven calibration sequence now permits an explicit
  stop after presentation fails while the last command is acknowledged. A
  failure to hide the overlay is retained separately from the stop outcome;
  uncertain device commands still cannot be retried or cancelled implicitly.
  This is an offline recovery path, not proof of hardware calibration.
- Existing offline source checks, model stages, Linux USB/HID primitives,
  calibration codecs and partial SDK bridge are described in FEATURE-PARITY.md
  and runtime-session-and-calibration.md. None proves live tracking.
- Point 2: added read-only sysfs discovery of Tobii candidates, explicit
  unambiguous selection, and a bounded reference device-info control read with
  profile validation. Tests use mocked sysfs and ioctl calls; topology/serial
  pairing and actual headset identity remain open.
- Point 2: an optional exact unit-information serial now gates authorization;
  calibration profile restoration automatically requires its recorded serial.
  HID auto-selection can be constrained to an exact USB topology, while
  ambiguous matches are rejected. Neither selection proves that the HID and
  Tobii interfaces belong to the same physical headset.
- Point 4: integrated unit-information and feature-lock request/response steps
  into the experimental session; 200 generated commands match source builders.
  Protocol framing, startup and physical stream validation remain open.
- Points 6 and 8: the provisional wearable verbose layout can now enter the
  real eye model and SDK-frame projection with explicitly supplied image/frame
  association. A synthetic output reaches the native getter. This does not
  verify the layout, live image association, clock mapping or tracking quality.
- Point 9: calibration commands now share the eye session's request broker,
  with synthetic tests for acknowledgment routing and timeout uncertainty.
  Device reconciliation, complete workflow and real calibration remain open.
- Point 9: a separate-process manual calibration client uses the existing
  opt-in local control socket, exposes pending and acknowledged command state,
  and does not retry mutations when a reply is lost. It requires an external
  target presenter; a VR calibration UI and physical validation remain open.
- Point 9: explicitly attested reconciliation of an uncertain calibration
  state is queued on the service thread without device I/O; it does not claim
  to observe the device. Automatic reconciliation remains unverified.
- Point 9 continuation: an opt-in Python mailbox now queues HTC calibration
  commands for service-thread execution and correlates device replies. Four
  experimental native calibration exports now use a local bridge; handle and
  error behavior, real calibration and target UI remain incomplete or unverified.
- Point 9: a user-directed point workflow sequences start, collection, compute
  and stop using acknowledgments. It retains opaque results and does not infer
  quality or rollback. Target UI and physical validation remain open.
- Points 7 and 10: Tobii's Windows system clock scales performance-counter
  ticks to microseconds; HTC splits and reconstructs its low 40 bits. The
  arithmetic is source-instruction checked, and the native bridge provides a
  Linux monotonic equivalent. Linux and Windows clock epochs differ, and
  live clock synchronization remains unverified.
- Points 7 and 10: `SRanipal_UpdateTimeSync` is exported and can request a
  service-thread clock sample through the opt-in local time-sync API. The
  request completes after a clock reply. The estimator separately rejects
  slow samples. The hosted client uses bounded retries for missing replies.
  Native-to-service tests are simulated; live timing remains unverified.
- Point 7: recovered 64-bit wearable callback header math and the HTC frame
  and timestamp extraction; 1,000 randomized source cases match. The same
  engine offset is applied to image callback time. The offset estimator now
  matches the original on 2,004 simulated exchanges. The service's ctrl1 and
  legacy USB clock paths are source-checked and can feed the estimator
  explicitly. Capability selection, live operation and hardware validation
  remain open, as does image/wearable association.
- Point 8: an experimental runtime joins complete image pairs and timed
  wearable samples with equal frame IDs, runs the eye model and publishes SDK
  frames. The equality policy is explicitly selected and is not yet proven
  for the device; different-ID image pairs are dropped.
- Points 4 and 8: the session can explicitly request the fields required by
  the current image and timed wearable decoders. Their serialized subscription
  bytes match the original builder; headset support and actual response
  coverage are unverified.
- Points 4, 7 and 10: a synchronous service pump joins handshake, explicitly
  selected periodic clock sampling, event publication and acknowledged
  shutdown. Simulated tests cover delayed clock acceptance and failures; the
  configured sampling interval and physical lifecycle are not source-verified.
- Points 4 and 10: a USB read whose deadline expires before submission is now
  treated as an empty poll instead of disconnecting the session. Likewise a
  ctrl1 clock read that expires before submission is deferred; legacy clock
  expiry before OUT is also deferred, while expiry after OUT ends the session.
  Both cases have simulated deadline-race coverage, not hardware validation.
- Points 4, 9 and 10: replies expiring between the broker's expiry scan and
  acceptance are now reported to the owning handshake or calibration. A
  calibration reply that passes the broker but misses its own deadline marks
  calibration uncertain without unnecessarily closing the tracking stream.
  Synthetic tests cover both timing boundaries.
- Points 2 and 10: an opt-in eye reconnect supervisor retries a missing device
  or a USB bulk-read disconnect at an explicit USB topology, with a required
  unit serial checked before authorization. Write failures, ambiguous devices
  and serial mismatches are not retried. The optional HTC HID is rediscovered
  at an explicit topology and must match an independently supplied HID serial
  before keepalive is started. Calibration-control sessions remain excluded
  because their recovery and state reconciliation are open.
  Tests simulate re-enumeration; real reconnect behavior remains unverified.
- Points 10 and 11: cooperating default frame producers now hold exclusive
  per-output leases and invalidate their own frames on orderly close. Native
  getter tests cover cleanup; a crash still relies on the reader's freshness
  timeout. The patched VRCFaceTracking SRanipal module's actual update methods
  have consumed synthetic eye and lip data and written selected unified values.
- Points 4 and 10: unsolicited nonstream events are retained in a bounded
  diagnostics queue instead of aborting the tracking pipeline. Their individual
  meanings and runtime effects still require reverse engineering.
- Points 4 and 10: an opt-in same-user read-only socket reports service and
  session states, clock synchronization, frame and drop counters, and observed
  pause, power-save, and calibration notifications. It is tested with simulated
  sessions; it does not establish live tracking or notification semantics.
- Point 4: the platform service's USB OUT chunk construction and IN channel
  mask/length interpretation are source-checked. The Linux link can reassemble
  inner messages across multiple envelopes. Channel assignment, transfer
  scheduling and real headset behavior remain unverified.
- Point 4: source-checked explicit USB channel open/close requests are now
  connected to the link and acknowledged session shutdown. Automatic channel
  allocation and actual device acceptance are not established.
- Point 2: the service's device-information OUT/IN sequence and its 24-byte
  query payload are source-checked and exposed as an explicit operation.
  Device-side effects and physical response behavior remain unverified.
- Points 4, 7, 8 and 10: a single synthetic integration test now covers the
  USB link, handshake, synchronization, event decoding, model, native getter
  and acknowledged teardown together. No physical USB operations occur.
- Point 8: a second explicit association policy retains the latest image pair
  for each wearable sample. This approximates the original camera's separate
  measurement getter and callback-populated image buffer, but scheduling and
  hardware correspondence remain unverified.
- Point 5: statically checked HTC's two 10,000-byte callback copies and
  first-then-second concatenation; implemented the resulting 100x200 model
  input. Raw stream conversion, side identification and timing remain open.
- Points 4 and 5: the supplied 64-bit engine selects wire stream 0x508 for
  limited images, distinct from ReVision's 0x50b full-image stream. The
  request and all known field types are decoded and source-checked on synthetic
  packets; region meaning, image dimensions, side and callback conversion
  remain unfinished.
- Point 5: source conversion of 8-bit 200x200 regions into 100x100 samples
  is implemented and one million pixels match the isolated original loop.
  Wire-to-intermediate record mapping matches 100 synthetic source cases, and
  the sequence gate matches 1,000 cases. A synthetic event pair reaches model
  input. Physical capture, side labels and timing remain open.

- Point 9 now has a synthetic end-to-end calibration persistence trial.
  A changed tracker ID saves its acknowledged blob under the owning serial.
  A new connection compares IDs and restores a differing saved profile before
  subscribing to gaze. The binary comparison covers the Windows branch for
  an absent local profile. Linux preserves the device by default and exposes
  the Windows clearing behavior through the explicit reference policy.
  Hardware persistence, angular accuracy and Windows comparison remain open.
