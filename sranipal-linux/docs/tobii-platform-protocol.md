# Tobii platform service and structured USB tracking data

The nested `DriverInstaller.msi` was extracted without installer execution.
Its only declared file is `platform_runtime_VR4U2P2_service.exe`, version
1.16.36.0. The extracted executable has SHA-256
`5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1`.
It is a 32-bit x86 PE, preferred base `0x400000`, with WinUSB/SetupAPI imports.
See `evidence/tobii-platform-service-pe.json`. Original vendor files remain
private investigation inputs, not distributed runtime components.

## Observed parser boundary

The service contains a source-path string ending in
`tracker_lib_usb/src/ttp/ttp_parser.c`. Its error paths identify
`parse_gazedata`, `parse_wearable` and `parse_wearable_foveated`. Other strings
identify wearable 3D gaze per eye/combined, pupil diameter/position and
calibration retrieval/application. These are evidence of supported code paths,
not evidence those streams currently work on the connected headset.

`parse_wearable` begins at VA `0x417b70`. It reads a field count through
`0x419050`, reads each field ID through `0x419040`, then dispatches IDs 1..33
using selector bytes at `0x418160` and six branch targets at `0x418148`.
The result retains field IDs and typed values. Unknown IDs go to a skip path.
The recovered table is `evidence/tobii-wearable-parser-fields.json`.

| Reader/output family | Field IDs |
|---|---|
| 64-bit integer storage | 1 |
| Three float32 components | 2, 4, 8, 10, 18, 20 |
| One float32 component | 6, 7, 12, 13, 29 |
| Two float64 components converted to float32 | 16, 17 |
| Two float32 components | 23, 25 |
| 32-bit integer storage | Remaining IDs through 33 |

This table does not yet identify gaze origin/direction or validity semantics.
Timestamp units and coordinate systems still need recovery. The result-type
labels above describe host storage, not the wire encoding, which has now been
recovered below.

The count wrapper adds `0x430` to the parser context and calls `0x41aaf0`.
That routine calls the typed 32-bit reader at `0x419b20`, checks the low 16 bits
of its value against `0x0bb8`, and extracts bits 16..27 as the count. The typed
reader first requires a tag byte of 5 and a length value of 4. The byte/word
readers are now traced; this describes an inner typed payload, not the
surrounding USB framing.

## Independent payload decoder

`src/sranipal_linux/tobii_wearable.py` decodes this inner payload offline.
Tag and length framing is one tag byte followed by a big-endian uint32 length.
Unsigned integer tags are 2 (32-bit), 5 (descriptor) and 6 (64-bit).
Tag 3 is a signed big-endian Q16 value: the source rounds the signed int32
to float32 before multiplying by 2^-16. Tag 4 is signed big-endian int64
converted to float64 and scaled by 2^-42. The wearable parser converts the
two-component wide numeric values to float32 after decoding.

Vector descriptors are 0x31f42 (three Q16 components), 0x21f43 (two Q16
components) and 0x21f40 (two wide fixed-point components). Field IDs are
prefixed by descriptor 0x20bb9 and then a typed uint32. The decoder preserves
field order and IDs without assigning guessed gaze semantics.

`tools/verify_tobii_wearable.py` executes only the original 32-bit parser
and its private-memory helpers in Unicorn, with bounded instructions/time
and no Windows loader or device APIs. Across 100 synthetic packets containing
all 33 fields, all 3,300 field values match bit-for-bit, including signed
fixed-point conversion and wide-vector rounding. See
`evidence/tobii-wearable-conformance.json`. This establishes the inner numeric
format, not real USB capture or calibrated gaze. Unknown IDs now use the
original's generic value-skipping policy: non-descriptor values have a
length-prefixed body; descriptor values contain a 12-bit child count and
recursively encode those children. `tools/verify_wearable_unknown_fields.py`
compared 200 synthetic packets with nested unknown values and a following
known field against isolated original parser instructions; every packet was
consumed and the following known field matched. See
`evidence/wearable-unknown-fields-conformance.json`. Skipped fields are omitted
from the Linux output. The Linux decoder deliberately imposes a 64-level
nesting bound, requires descriptor length 4, and rejects more than 256 fields,
payloads over 64KiB, truncation and trailing bytes. The original skip does not
check the descriptor length before reading its four-byte value. This comparison
does not establish device behavior or support for future field semantics.

## Event dispatch and offline framing integration

The original dispatcher at `0x414ea0` classifies raw message type `0x53`
through the selector table at `0x415244` and branch table at `0x415228`.
Its selected branch `0x414ee0` sets internal class 3. That class uses opcode
dispatch at `0x4150f3`; entry 5 in the table at `0x4152b0` selects `0x415153`,
which calls `parse_wearable` at `0x417b70`. Thus opcode `0x505` identifies
wearable data; `0x509` takes the separate foveated parser. The source-hashed
verifier now checks both dispatch tables.

The platform service distinguishes responses (`R`, 0x52), tracking samples
(`S`, 0x53), and asynchronous tracker notifications (`N`, 0x4e). It copies
the message ID for all three classes. Only a response can complete a pending
request. Live streaming and recorded replay accept nonzero sample IDs.
One hundred wearable packets went through the original outer dispatcher and
typed parser, including 99 with nonzero IDs. All 4,950 decoded fields matched.
Wearable comparison

The Linux USB service delivers notifications in arrival order alongside stream
samples and responses. A profile change, pause, or frequency notification can
share an ID with an in-flight request. It updates the corresponding observation
and leaves the request pending. Rejected notification values leave the prior
observation in place. The diagnostic counter `rejected_tracker_notifications`
records malformed notification payloads or failed status in the platform profile.
State notification comparison

The separate `0x509` foveated event dispatcher calls the parser at
`0x418190`. Its six known fields decode as uint64, uint32, three Q16
vector3 fields, and one Q16 scalar respectively; unknown IDs use the generic
typed-value skip. `tobii_foveated.py` implements this inner payload and an
explicit packet adapter. The isolated original parser matched all 600 known
field values and packet consumption across 100 synthetic packets; see
`evidence/tobii-foveated-conformance.json` and
`tools/verify_tobii_foveated.py`. This is ordinary instruction-level analysis,
not REA decompiler evidence: the REA Hopper provider was held by another
session. Field semantics, subscription availability, downstream conversion,
actual events and hardware behavior have not been established. The Linux eye service can subscribe with
`--include-foveated`. With `--diagnostics`, `sranipal-linux-status` reports
the sample count and the latest 52-byte callback record as hex. This optional
stream uses its own source timestamp. A foveated event alone cannot publish
an SDK eye frame. Firmware acceptance is unverified.
The offline `readout` command exposes foveated field IDs and raw decoded
values, in order and without assigning semantic names, for either inner-service
or explicitly framed USB capture files.

The parser labels this event as internal type 13, which the original service
dispatches to its numeric callback-record conversion at
`0x643b66..0x643cbd`. `foveated_native_record` reproduces the zeroed 56-byte
intermediate before callback slot 0x138: field 1 occupies bytes 0–7, field 2
bytes 8–11, fields 3–5 three consecutive float vectors, and field 6 a float
at bytes 48–51. The source only writes field 2 when its value is 0, 1 or 2;
an out-of-range duplicate retains the previous value. The original isolated
converter matched 105 synthetic records, including empty and duplicate-field
cases. The oracle stubs only private-memory memset and stops before callback
dispatch; see `evidence/tobii-foveated-conformance.json`. The record does not
establish field names, gaze semantics, live subscription behavior, or hardware
parity, and is not an SRanipal API frame.

Tracing also located a callback string `wearable_callback` associated with
code around `0x60e6d0`. It copies a different structured representation into
an internal event; the connection from the generic 33 fields to that structure
has not yet been established, so this is a next trace target rather than a
completed gaze-field mapping.

The next conversion callback is now identified at `0x61e370`: constructor
`0x619fe0` installs its pointer in the callback table slot corresponding to
offset 0x114. Its numerical store block at `0x61e3ec..0x61e6f4` reads the
208-byte record and writes a 252-byte callback record. The more distant
`0x60e6d0` callback remains a later layer; do not conflate these two formats.

## Intermediate wearable record conversion

Following uses of the decoded 0x210-byte field entries located converter
`0x642860`. It zeroes a 208-byte local record and uses the same 33 field IDs
to populate it, with a dispatch table at `0x642cf8`. For fields 18 and 20 it
also writes presence markers at record offsets 0xac and 0x98 respectively.
This record is passed through callback slot 0x114 of the consumer context;
that callback's connection to named gaze fields is still to be established.

`wearable_native_record` reproduces this intermediate layout independently.
The verifier now runs the original converter through `0x642ca8`, stopping
before callback dispatch, and compares all 208 bytes for the 100 synthetic
33-field packets. Every byte matches, including the presence markers. An
additional zero-field comparison verifies the zeroed missing-data record.
Only bounded original parser/converter instructions and a private-memory
memset helper run; no Windows loader, runtime service or device operation runs.
These intermediate bytes are not SRanipal frames and must not be published
as such. Field coordinates and units remain unassigned.

## Callback record conversion and validity

`wearable_callback_record` independently reproduces the 252-byte assignment
block. It preserves the 16-byte header, converts integer flags to booleans,
applies the source's nonnegative-value validity rules, clamps two per-eye
coordinate pairs to [0,1], and constructs the small condition-code list.
One validity test checks only the second coordinate component; that behavior
is retained instead of replacing it with a guessed symmetric rule.

The verifier now compares all 252 bytes for the same 100 synthetic packets,
with randomized initial output bytes to expose untouched array entries.
All match. The original numeric block executes without its Windows exception
prologue, locks or callback dispatch; source registers and private buffers
are initialized explicitly. Production output defaults unused entries to zero.
The two per-eye groups occupy callback offsets 0x10 and 0x58, each 72 bytes.
Their formal API field names/units and the subsequent SRanipal transformation
are not yet established by this comparison. The conformance report retains
`gaze_field_semantics_verified=false` and `hardware_verified=false`.

The supplied 64-bit Tobii engine's wearable callback invokes a separate
per-eye conversion at RVA `0x2be10`. It copies measurement fields from each
72-byte service eye block and changes six 32-bit validity values to byte booleans using equality
to one. The source writes only the boolean byte, preserving surrounding
padding. `engine_eye_from_service` reproduces this routine and matches all
72 output bytes on 2,000 randomized inputs with canary padding; see
`evidence/engine-eye-conversion.json`. The provisional wearable adapter now
applies this conversion with zero-initialized padding. The engine's actual
buffer initialization and live behavior still require verification.

`engine_wearable_from_service` translates the callback's full numeric block
into its 248-byte internal queued payload, including combined vectors,
validity bytes, a ten-entry improvement list, and the engine's mapping of
service improvement codes 0..4 to 1..5. It rejects more than ten entries,
as the original does, and preserves untouched bytes when an initial buffer is
provided. All 248 bytes match the isolated original blocks across 1,000
synthetic cases. The engine later expands that payload into the registered
HTC callback at RVA `0x1593c0`. `htc_callback_from_engine` reproduces the
260-byte numeric callback layout, including timestamp adjustment, expansion
of validity bytes to 32-bit values, and reversal of the improvement-code
mapping. All 260 bytes match the original numeric instructions across 1,000
synthetic cases, including untouched entries and unknown codes. The wearable
adapter now composes these conversions before the HTC conversion. Actual
queue scheduling, buffer initialization, USB traffic and live tracking
remain unverified.

## Implication for replacing the host runtime

Repeated wearable field IDs are accepted and applied in source order. The
source comparison now includes 50 packets containing all 33 fields twice,
matching 4,950 field values and both callback-record stages across 100 packets.
The measurement and clock adapters now retain this behavior instead of
rejecting repeated IDs; the final timestamp also follows the final field-1
assignment. See `evidence/tobii-wearable-conformance.json`. This verifies
offline conversion behavior, not live traffic or device semantics.

The presence of gaze/wearable parsers in the USB tracker library makes recovery
of the existing device tracking stream a concrete next investigation path.
It suggests some tracking information may already be produced by headset
firmware. It does not yet prove where all image processing, gaze computation
or user calibration runs, or that replacing the host service alone preserves
Tobii's results. Trace the callers, field conversion, subscription commands and
calibration transactions before deciding an entirely new gaze estimator is
necessary. Preserve firmware and calibration data; no flashing is required
for this static investigation.

No Windows service was started, no device was accessed and no firmware was
uploaded during this work. Hardware wake/enumeration and actual stream capture
remain unresolved.
