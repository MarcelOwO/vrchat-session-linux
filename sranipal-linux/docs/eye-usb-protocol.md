# Pro Eye USB protocol and startup comparisons

`src/sranipal_linux/eye_capture.py` itself **does not access USB devices**.
It decodes recorded device-to-host bytes and saves 200×200 grayscale PGM images.
It also constructs reference protocol negotiation and authorization messages in
memory. The separate live session and USB transport use these builders to
communicate with the headset. Wearable gaze has been demonstrated on hardware;
authorized stereo image acquisition remains unverified.

This module adapts the GPL-3.0 ReVision code by Blue-Doggo and contributors at
commit `05ce5f981a2311473d35f7920238426af80f09a7`:

- https://github.com/Blue-Doggo/ReVision/tree/05ce5f981a2311473d35f7920238426af80f09a7
- `ReVision.EyeDevice/EyeDevice.cs`
- `ReVision.EyeDevice/EyeDevicePlugin.cs`
- `ReVision.EyeDevice/Platform/BasePacket.cs`
- `ReVision.EyeDevice/Platform/Server/SImageCollection.cs`
- `ReVision.EyeDevice/Platform/Client/*.cs`

The reference credits Spotlight (https://github.com/spotlightishere) for help
discovering the packet structure. The GPL-3.0 text is retained as
`COPYING.ReVision`; retain this notice with derivative distributions.

## Reference device profile

USB VID:PID `2104:020f`, interface0, bulk IN0x83, bulk OUT0x05.
The ReVision profile requires platform `VR4U2P2`, server `3.4.0-ee6bcb43`
and firmware `2.41.0-942e3e4`. The platform-service profile checks the
platform and embedded firmware version and reports the server version when supplied.
The Linux platform service advertises protocols 65536 through 65544 and records
the version the device selects. The original negotiation callback stores the
returned uint32, including values outside the advertised list. Subsequent USB
operations have their own version requirements. On connection the public tracker
properties query requires at least 65540. The ReVision profile retains its
65544 requirement. Physical operation at each version remains unverified.

The connected headset returned a four-byte tag-2 integer during the first
acquisition trial. The Windows dispatcher uses this tag for upgrade and
challenge replies. It decodes the four unit-information strings, copies them
to fields of 128, 64, 64, and 128 bytes, and reserves their last byte for NUL.
Linux uses the same visible strings for the serial, model, line, and firmware.
Twenty field comparisons cover ordinary values, embedded NULs, and the buffer
boundaries. A host retry is required to confirm live acquisition.
Startup response comparisons

The upstream initialization order is vendor control request48, device-info
request48, unknown control requests70/65, protocol upgrade1000, unit-info1420,
challenge1900, HMAC-MD5 response1911, subscribe1220 (stream1291), feature-lock1915.
The reference also uses a separate HTC HID keepalive. Do not treat the packet
builders as a complete initializer. No firmware update command is implemented.

The installer follows a more specific initialization sequence. After protocol
negotiation its USB tracker checks PPU state via opcode 1600. A successful
return permits the on-connected callback to request unit information through
opcode 1420. Failure exits initialization before the callback. The PPU check
belongs to access control. Linux now performs this step when using the
`platform-service` response profile. The reply contains exactly three uint32
fields. When the first is nonzero and the third is zero, the runtime requests
a challenge (1900) for the feature ID in the second field. It computes the
original HMAC-MD5 response using the 32 ASCII bytes passed by Windows, preserves
the challenge reply's feature and slot, and sends opcode 1910. An acknowledged
response allows metadata acquisition. Otherwise, a state requiring no further
exchange proceeds directly to metadata. A rejected, malformed or expired
required reply stops startup. Feature-1001 authorization for limited images
is a separate exchange, scoped to that subscription as described below.

The isolated original startup helper, request builders and MD5 instructions
matched 243 simulated state/request cases, including 54 challenge responses
and 27 typed-field cases. USB submissions, reply release and diagnostics were
stubbed. No hardware commands were sent by that comparison. The running
wearable-only session was not restarted. The on-device PPU values and any
effect on limited-image authorization remain unverified. Trial progress and
diagnostics expose `ppu_state`; `ppu_authorized` indicates that this session
received the conditional authorization acknowledgment, not that images have
been authorized or received.
PPU startup comparison
Windows caller and response checks

The camera DLL's embedded license identifies logical feature **1002**. This
does not mean USB challenge requests should contain 1002: the platform service
at `0x628b3f..0x628bcb` translates logical IDs 1000/1001/1002 to device IDs
1000/10002/1001 respectively. The current challenge request for **1001** is
correct for this camera. The supplied key matches the existing implementation.
The service also computes the 16-byte authorization trailer as MD5 of the
client's signing public key followed by its lowercased process basename in
UTF-16LE, without NUL. The 270-byte public key and `sr_runtime` basename in
the supplied camera license reproduce the existing trailer exactly.

The `platform-service` response profile now follows the original `0x636620`
helper by preserving both feature and slot returned by the challenge and
accepting an empty challenge blob. The earlier code discarded these fields
and always replied with 1001/0. The separate ReVision profile retains its
reference behavior. The original HMAC and serialized requests match Linux in
90 synthetic cases, covering nonzero slots, returned feature values, empty
challenges and lengths through 4096 bytes. The live headset's feature/slot
values have not been observed in this investigation, so this discrepancy is
not established as the cause of the earlier image rejection. The logical ID
mapping, key and trailer are ruled out as mismatches with this installer.
Camera authorization comparison

The Windows PRP subscription dispatcher at `0x60125c..0x602307` unlocks
logical feature 1002 immediately before subscribing to limited images (PRP
selector 11), then relocks it after the subscription returns. It relocks even
when the subscription fails; an unlock failure prevents the subscription.
Wearable measurements, foveated gaze and diagnostic images do not use this
feature exchange. The platform-service profile now follows this scope instead
of unlocking before all other startup requests. For HTC's normal stream pair,
the sequence is metadata, optional catalogue/profile/frequency setup, wearable
subscription `0x505`, challenge `1900`, authorization `1911`, limited-image
subscription `0x508`, and relock `1915`. Wearable-only startup omits that
camera-access exchange entirely. The separate ReVision profile is unchanged.

The original dispatcher matched 336 simulated cases across PRP selectors,
authorization failures, subscription failures and relock return values.
Linux also attempts relocking after a malformed image-subscription reply or
timeout, then reports the original failure. Its existing requirement for a
successful relock acknowledgment remains stricter than the Windows dispatcher,
which ignores the relock result. A rejected, malformed or expired relock stops
Linux startup without retrying or subscribing to later streams. The local
fallback for an explicitly denied image stream waits for relock before exposing
the accepted gaze stream. Actual device behavior with this sequence is unverified;
the user's running session was not restarted.
Subscription access scope

After reading unit information, the Windows on-connected callback queries
public device properties with opcode 1330. The USB implementation supports
this request from protocol 65540 onward. The caller requires the integration
type field to be present. It also reads platform type, sub-platform type, lot
ID, integration ID, calibration version and calibration date when supplied.
The read decoder preserves empty strings and the original C-string limits.
Linux then reads tracker state (opcode 1490) and initializes the observed
paused, power-saving and calibration flags when the corresponding fields are
present. During streaming, `query tracker_properties` requests another metadata
record. The diagnostic snapshot includes the integration and platform types,
sub-platform type, and calibration version. The trial also records the
negotiated protocol even if a later startup operation fails.
Repeated fields use the last value. Three additional Boolean properties
retain their field numbers because their names have not been established.
Tracker properties conformance

## Stream discovery and subscription

Two physical trials acknowledged the wearable stream and returned
`0x20000505` at request 8 for limited images. The Windows reply decoder
maps this wire status to parser enum 14 and names it
`TTP_PARSER_ERROR_PROTOCOL_UNAUTHORIZED`. The error identifies the rejected
request. The device does not give the reason for the missing authorization.
The full Linux pipeline surfaces the rejection and records the previously
accepted streams. The standalone wearable-only trial subscribes exclusively
to `0x505` and publishes the measured verbose fields. A full tracking trial
still requires the stereo images.
Binary comparison

With `--allow-wearable-fallback`, the packaged service retains an acknowledged
gaze subscription when limited images receive this specific denial. It still
requires a successful feature-lock response and clock synchronization for
timed frames. Startup obtains both streams when authorized. The diagnostic
fields `limited_image_subscription_error` and `effective_eye_association`
expose the negotiated outcome. In the wearable case the recorded timing header,
SDK measurements, module capabilities and shutdown subscription list all
follow the single accepted stream.

During hosted startup, the Linux platform-service profile sends opcode 1200
after metadata and before applying calibration or subscribing to streams. The Windows service
sets up its capabilities by calling the tracker's stream enumeration method
at 0x63d8d0. An error from this required step aborts hosted startup. The direct
headset capture can subscribe without running the host capability setup.

Use `sranipal-linux-device query stream_types` when the same-user
device-control API is enabled, followed by `sranipal-linux-device result REQUEST_ID`.
Each row includes the original wire ID, the platform callback's stream type,
one unsigned value and two C strings. Their field meanings are unconfirmed.
The text fields preserve the first 63 bytes up to NUL using Latin-1 for the
byte-to-text mapping. Diagnostics show which requested IDs were absent from
the last catalogue. The device's actual subscription acknowledgment determines
whether the session subscribes. The Windows response decoder and callback
matched the Linux output for 93 entries, including duplicates, unknown IDs,
and both sides of the decoder's 75-entry limit.
Stream catalogue comparison

To read the fields offered by a specific stream, run
`sranipal-linux-device query stream_columns 0x505` for wearable gaze or
`sranipal-linux-device query stream_columns 0x508` for limited images, then
fetch the submitted request ID. Decimal wire IDs are also accepted. The
response identifies the stream and preserves each original column ID, two
additional numeric fields, and both 63-byte C strings. A column query leaves
the active subscription field list intact. Fourteen Windows selector mappings
produced matching requests. The response decoder and Windows callback matched
91 column records, including the 73-entry boundary. Device-specific field IDs
and availability still require a hardware read.
Column enumeration comparison

For wearable gaze, limited images, foveated gaze and the ReVision image
stream, the USB subscription and removal methods use opcodes 1220 and 1230
across all nine advertised protocol versions. All 216 combinations of stream,
direction, version and simulated transaction status matched. Stream support
and delivery on each firmware still need physical measurement.
Subscription comparison

## Framing ambiguity requiring a real capture

The bundled platform service provides stronger evidence for its own USB
transport than the upstream serializer alone. Its inbound parser at
`0x40b418..0x40b4ca` reads a little-endian channel bitmask and a length that
includes the eight-byte envelope, then dispatches the body incrementally to
the selected channels. Its outbound writer at `0x40b130..0x40b1c5` sends a
little-endian channel index and body length, splitting bodies into at most
4,087 bytes and shortening a 512-byte multiple by one byte. Outbound fragment
bytes match isolated original instructions for 549 fragments; incoming header
values match for 1,000 cases. The Linux platform-service profile uses 16 KiB
bulk reads from endpoint 0x83. As each read arrives, complete inner messages
go directly to the selected channel. A complete gaze message can be returned
while a following image in the same envelope is still incomplete. A timeout
between those reads preserves the partial image. In a 20,369-byte stream,
the original dispatcher and Linux agreed on the messages delivered after
each read at five transfer sizes, including 16 KiB. The platform-service
transport now queues four 16 KiB bulk-IN transfers before the first channel
opens. Executing the Windows allocation loop and successful completion path
with USB calls stubbed confirmed this depth and same-slot resubmission.
Linux delivers bytes in submission order, including when completions are
reaped out of order. A poll timeout preserves the queue and any partial
service message. Physical cadence and latency have not been measured.
USB framing results

Linux retains each request structure and its buffer until the completion is
reaped. Closing the last channel cancels and reaps the remaining reads.
A terminal input error closes the descriptor before releasing the buffers.
The reader polls for `POLLOUT`, the readiness flag usbfs uses to report a
completed asynchronous request on a read/write descriptor.
[Linux usbfs poll implementation](https://codebrowser.dev/linux/linux/drivers/usb/core/devio.c.html#usbdev_poll)

`ServiceLink(transport, platform_channel=...)` selects this source-derived
fragmentation and reassembly profile. Channel allocation, inter-transfer
scheduling, exact device/profile compatibility and hardware behavior remain
unverified. The older explicit length modes remain available for comparing
other captures. No device commands were sent during the source checks.

The same service initializes twelve numbered channel slots, selects the first
unused slot and opens it with vendor/interface OUT request `0x41`, value equal
to its slot number, index zero and no payload. It closes a slot with request
`0x42` and the same fields. Isolated source instructions match both requests
for all twelve indices; see `evidence/usb-channel-control-conformance.json`.
Linux exposes these operations explicitly: create a platform-channel link,
call `open_platform_channel(deadline)` before starting the session, then use
the session's acknowledged stop to close the channel. A failed transfer leaves
the state uncertain and is not retried. The launcher's opt-in `--channel auto`
chooses the first locally unused slot, matching the observed selection policy;
failed slots remain uncertain and are skipped on that handle. It does not
query device state left by earlier processes or prove global channel ownership.
USB interface claiming is still required and automatic allocation across other
drivers, device acceptance and cold startup remain unverified. Closing the
link after a failure releases the USB handle without claiming channel closure.

For device information, the service sends vendor/interface OUT `0x30` with
the 24-byte payload `010000000000000001000000040000000000000000000000`,
then reads up to 512 bytes with IN `0x30`. Both setups and the payload match
isolated source instructions; see `evidence/device-info-query-conformance.json`.
`LinuxEyeUsb.query_device_info` performs this exchange in the headset trial and
the installed user service. A short or failed OUT ends startup. A read-side
disconnect after a fully transferred request follows the normal reconnect
policy. An acquired replacement handle starts a new metadata transaction.
`--info-method read` remains available for IN-only acquisition of a prepared reply.

With `--response-profile platform-service`, the decoder returns the platform
type, firmware version, T2 server version and optional upgrade protocol
version. The original parser selects these four property names, ignores
unrelated lines and treats the first equals sign as the delimiter. The
device-information length and required tracking profile are checked before
opening the USB channel. The diagnostics socket and eye trial expose the
selected fields as `usb_device_info` and the selected tracker clock as
`clock_method`. Seven synthetic property lists matched the original parser.
Executing the installer's query and firmware comparison with stubbed USB
accepted both a different T2 server build and an absent server string when
firmware matched. A different firmware took the mismatch branch. Linux ends
startup for that case. Reference results

The reference outgoing serializer stores `payload_bytes+26` in its length field
while sending `payload_bytes+34` total bytes. Its receiver instead compares that
field directly to total received bytes. This agrees with the direction-specific
length interpretation above, though the platform service can fragment messages
and routes inbound data by channel mask. The older offline decoder still
requires an explicit `total` or `excludes-prefix` choice and assumes one inner
message per envelope. The CLI expects concatenated bulk-IN payload bytes, not
a whole usbmon/pcap file with transport headers.

Both directions use little-endian direction/length and big-endian remaining
header fields and typed values. Parser storage is capped at1MiB per packet;
fragmented and coalesced input is supported. Invalid lengths/types, unknown
image columns, duplicate columns, missing fields, unsupported image lengths,
multiple regions, and trailing bytes fail explicitly.

ReVision extracts the low bit of an OR across the region configuration fields
to decide left/right. This implementation preserves that behavior, without
claiming that its semantic correctness has been verified on the hardware.

## Offline use

```bash
PYTHONPATH=src python -m sranipal_linux.eye_capture bulk-in.bin decoded-frames \
  --length-mode total
```

The destination must be new. File writes refuse overwriting existing images.
Synthetic parser tests check byte framing and malformed-packet rejection;
they cannot establish physical camera access, image orientation, true channel
order, firmware compatibility, or cold-start tracking.

The reference README requires initializing the headset once through Windows
VRCFT/SRanipal. Cold-start initialization under Linux remains a separate,
unresolved milestone. The next step is to connect the headset, inspect its USB
descriptors, acquire a bounded reference capture, resolve framing, then add a
version-checked PyUSB transport with finite read/write deadlines and explicit
session cleanup. Such a backend must not report success until it has decoded
real frames from both eyes.

During orderly eye-service shutdown, gaze and status notifications can arrive in
the same USB read as unsubscribe acknowledgments. The Linux session processes
the correlated replies and retires subscriptions in reverse order. Once shutdown
has started it discards unsolicited notification bodies. On the final
acknowledgment it closes the channel and clears live property, clock, stereo
image and calibration observations. A missing or rejected unsubscribe reply
still fails shutdown. Coalesced notifications and replies have been exercised
with a simulated byte stream; on-device timing remains unverified.

The USB link preserves the wire order of correlated replies and unsolicited
events within a read. For example, when images bracket a successful subscription
reply, the first image enters the bounded auxiliary-event queue and the second
becomes eligible for tracking. Fragment boundaries and the number of messages
in one read do not change that subscription decision.

A single read can also contain gaze and stereo events on either side of the
final startup acknowledgment: image relock for the normal HTC pair, wearable
subscription for wearable-only mode, or a later optional stream subscription.
The eye service uses their position relative to that acknowledgment when leaving
startup. HTC buffer mode retains subscribed startup images for the first streaming
gaze sample; startup gaze is discarded. The latest-image and matching-frame-ID
modes begin collecting both streams after startup. A synthetic platform-channel test compares SDK publication
for separate reads and for the same messages in one read.

The clock estimator retains the host completion timestamp and round-trip time
of the sample that supplied the current offset. A newly accepted but slower
exchange may leave an older sample selected. Diagnostics expose these as
`selected_sync_host_after_us` and `selected_sync_round_trip_us`.

For experiments that require a bounded clock age, the eye launcher accepts
`--max-clock-age SECONDS`. It skips incoming wearable samples once the selected
offset is older than this limit and counts them in
`clock_age_dropped_measurements`. Image callbacks continue, and timed gaze
resumes when the selected offset meets the age limit. This option governs the
offset used when decoding gaze. Image-to-gaze pairing has separate age controls.
The default retains the recovered estimator's offset across rejected exchanges.

A USB bulk input timeout or `EAGAIN` leaves the current session and partial
message intact for the next poll. If an input ioctl returns `EINTR`, the
transport retries the read within its original monotonic deadline. A reported
endpoint stall (`EPIPE`) still closes the link; the runtime does not issue
an endpoint reset. The transport does not replay an output transfer when the
ioctl reports an interruption.

### Replaying platform USB input

To inspect a saved stream of bulk IN bytes from the platform channel, run
`sranipal-linux-readout capture.bin --format platform-usb --channel 2`,
substituting the selected channel number. This uses the same envelope
and fragment decoder as the Linux USB service. The input must contain the
bulk payload bytes; usbmon or pcap container headers require extraction first.

Add `--allow-partial-measurements` to inspect wearable samples with omitted
per-eye fields. Missing measurements have their SDK validity bits cleared.
For example, if only field 27 supplies an eye-relief hint, the hint appears
in the output and `tracking_improvement_fields_complete` is false. Live
diagnostics expose this same completeness flag in `last_publication` when
source field presence was retained. Null indicates unavailable provenance.

For SDK-level comparison, supply `--sdk-clock-offset-us N` to the same
command. Use a capture of an already streaming session. The readout passes
the selected channel's image and wearable events through the Linux eye model,
expression history and SDK projection in capture order. It emits one JSON row
per published eye frame with the source image IDs and timestamps. An empty
image list identifies the initial zero-filled HTC buffer. The command does
not open USB devices or publish frames to live clients.

Use the measured signed clock offset for the capture segment, or zero for a
device-relative comparison. Replay holds this offset fixed. It cannot
reconstruct clock updates, sensitivity changes or model history that occurred
before recording. Start from a fresh stream for comparisons that depend on
expression history; split recordings at session restarts.

A Linux `--record-clock-offsets` capture starts with the eight bytes
`SREYET02` followed by one association byte (0 for HTC buffer, 1 for latest image,
2 for matching frame ID, 3 for wearable-only). Legacy files begin with `SREYET01` and omit this byte.
Each record begins with a little-endian uint32 service-message
length and int64 clock offset in microseconds, followed by the complete inner
service message. Image records before initial synchronization use zero in the
unused offset field. `--format timed-eye` replays SDK gaze using each wearable
event's recorded offset, including when a later image completes a pending match.
Legacy recordings default to HTC buffer association unless the caller specifies
`--association`. Expression history begins at the first event.

### Wearable convergence observation

The Rust eye producer's generation report, stream trace and offline replay
expose `wearable_convergence` with the raw device `source_timestamp`, `valid`
and `value`, matching the Python readout. A sample with both fields 28 and 29
can carry a numerical value even when its validity flag is false. A successfully
decoded sample missing either field clears the observation. A rejected packet
does not replace it. The live observation clears when its connection closes.

The supplied Tobii engine copies these fields into its callback at offsets
`0xc8` and `0xcc`. The HTC camera's conversion leaves the public SDK convergence
fields untouched. The separate observation preserves that distinction. The
physical units and device accuracy still require measurement.
Callback conversion checks
and HTC projection checks.

### SDK camera availability before the first measurement

The standalone Rust producer announces its negotiated camera mode as soon as the
tracker starts streaming. VRCFaceTracking can initialize the camera at that
point. SDK polling returns `DATA_NOT_FOUND` (13) until the first measurement.
A gaze sample with both eyes invalid still comes from an available camera.
Neither the SDK camera availability flag nor the raw `no_user` byte establishes
whether the headset is physically worn.

A kernel lock binds the availability record to one streaming generation.
Stopping the producer or losing its process releases the record. A supervisor
waiting for a tracker can hold the output reservation across reconnects. That
reservation alone does not advertise an available camera. Windows camera
property 14 checks its private device pointer and state byte independently of
measurement data. Original property comparison
