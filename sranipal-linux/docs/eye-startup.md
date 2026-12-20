# Eye camera startup: evidence and next host diagnostic

The current observation reported by the main investigation is that HTC control
device `0bb4:0309` appears on Linux, but Tobii camera device `2104:020f` does not.
These are different USB functions. The HID node number
is not stable and must be discovered through sysfs each time. A working HID
control interface does not establish that the eye cameras are powered or that
tracking frames are available.

## Known reference keepalive

ReVision commit `05ce5f981a2311473d35f7920238426af80f09a7`,
`ReVision.Vive/ViveDevice.cs`, reads64-byte HID input reports matching prefix
`03 d0 2c`. It computes CRC32 from device serial bytes and the last two bytes of
the input report, then sends a64-byte feature report:

| Offset | Value |
| --- | --- |
|0|`04` (report ID)|
|1..2|`78 29` (little-endian command0x2978)|
|3|`38`|
|0x0a|`08`|
|0x2f|`(crc >>25) \|0x80`, truncated to byte|
|0x30|`crc >>17`, truncated to byte|
|0x31|`crc >>9`, truncated to byte|

Remaining fields in that reference report are zero. ReVision sends periodically
with500ms delay. Its README still requires a Windows SRanipal warm initialization;
the existence of this keepalive is not evidence that it powers up a cold camera.

SRanibro commit `0cb05ad8f4f51d2945a0350d9dd923f5e5629d1b`,
`sranibro-app/src/device/vpe_hid.rs`, contains a Windows-only diagnostic for the
same report. Its own result text labels accepted feature reports **PROMISING**
and asks the operator to check whether `2104:020f` appears without SRanipal. It
does not establish confirmed Linux cold-start. Its CRC helper starts with zero
and uses reflected polynomial0xedb88320; ReVision uses .NET Crc32. The CRC convention is now resolved against the original DLL below. Serial
encoding, report lengths and firmware acceptance still require a live check.
The raw no-complement accumulator in that diagnostic must not be copied into
the Linux sender: it differs from the original DLL.

## Original installer machine-code evidence

Artifact: `eye_camera_device/vive_pro_eye/libEChipConnection.dll`.
SHA-256: `bec4b3206fdbfdc2a32cb56dd7dbe7a2da3782cfd6b8a99395355918be00f38a`.
Virtual addresses below use preferred PE base0x180000000.

- Export `EnableEyeFeature`, VA0x180009810, checks its second argument for1 or2,
  calls helper0x180008960, then helper0x180008100. Unsupported argument values
  return4; helper failures are mapped to error returns. This is a control path,
  not a direct exported image stream.
- Helper0x180008100 constructs a64-byte feature request with report ID04,
  command0x2978 and length byte38 at VA0x1800086df..0x180008717. It initializes
  payload byte0 and byte8 to1 at0x1800086f9..0x180008700 and sends through imported
  `HidD_SetFeature` at0x18000878d. It then issues `ReadFile` and recognizes status
  prefix03+d02c at0x180008846..0x180008850, inspecting a returned status byte.
  This establishes an initial request/status exchange in the original DLL.
  Its exact meaning (query versus cold-power enable) is not yet established.
- Another path constructs command0x2978 at0x180009391, reads status, takes the
  final two report bytes at0x18000943c..0x18000944a, and calls CRC helper
  0x1800014f0 at0x180009499. It assembles the three response bytes at
  0x1800096f2..0x18000970c and sends command0x2978 again at0x18000971d onward.
  The payload constant places08 at payload offset6, matching full report0x0a.

These observations corroborate the public keepalive protocol and expose a
distinct original initialization request. They do not justify assuming that a
single copied packet is a complete camera startup sequence. No original DLL
was executed, and no HID request was transmitted during this static inspection.
The disassembly is retained in the investigation workspace `work/echip.asm`.

## Original camera-worker startup ordering

The supplied `EyeCameraDevice.dll` has SHA-256
`ccc0ab234dbc044cc125473aa28eeec95d610101e206182b4c2eb5b8000875a7`.
Its startup worker begins at VA `0x180008250`. Direct imported calls are
recorded in `evidence/eye-camera-startup-imports.json`; the retained disassembly
is `work/eye-camera-startup.asm` in the investigation workspace.

The successful path is:

1. Call `libEChipConnection!EnableEyeFeature` with `CL=1`, `EDX=1`
   at `0x18000830f`. A nonzero return takes an error path and skips Tobii startup.
2. Call `EyeDeviceConfiguration!FindDevice` at `0x180008504`. The worker checks
   the returned output byte, tries at most five times, and calls `Sleep(2000)`
   after each unsuccessful attempt. A false output after the loop takes an
   error path. This output is a vendor discovery result; its precise relation
   to Linux USB enumeration has not been established.
3. Create the Tobii API at `0x1800086f5`, enumerate local device URLs at
   `0x1800088f7`, and create the device with `tobii_device_create_ex` at
   `0x180008b55`.
4. Query device information, subscribe to wearable data at `0x180008f9e`
   and limited images at `0x180008fd8`, then wait for/process callbacks.
   Reconnection and cleanup paths are present as well. The import ledger
   records static address order, not a guarantee that every call executes.

`EyeDeviceConfiguration.dll` also exports `PeriodicPowerSignal` at
`0x180006ed0`. That function calls the same `EnableEyeFeature` import with
`CL=1`, `EDX=1` at `0x180006ef7`. The desktop service dynamically resolves
this export. While eye tracking is enabled it calls the available function,
then requests a two-second sleep. On the reference success path the driver
probes the device, requests status, waits for ten matching reports, responds
using the last report, and queries final status. A failed probe can return
before sending a feature report. The default Linux keepalive worker responds
to incoming status on its own cadence. With `./start-tracking --desktop-eye-power`,
one owner handles the camera startup, discovery and enabled desktop polls. Each
exchange opens the status interface for the information read, initial query,
reply and final query in order. It verifies the original port and serial on each
open, including when a node number changes. The settings monitor waits two seconds
after an exchange finishes. The imaging and facial SDK loops run independently.
Windows settings-monitor replay ·
Power function replay with simulated I/O

The probe preceding the exchange selects HTC product `VIVE Pro` on the FF00
usage page, usage 0001, and issues a 64-byte information feature read. Failure
to open that interface ends the attempt. Once open, the desktop path continues
even when the feature read fails or the response's identity byte differs from
1. The SDK's separate headset identification check uses that byte more strictly.
Original driver probe replay

The opt-in launcher checks the first enable result, then performs a new power
exchange before each Tobii USB discovery attempt. It allows up to five attempts
with a two-second delay after a failure, within the configured discovery timeout.
The Linux reader requires a fresh complete HID input report, and ends an
unanswered read after ten seconds. The Windows receive loop can inspect the
previous contents of its input buffer after a timeout. Linux exposes the most
recent power result and the information fields through the eye diagnostics.
Cold startup and physical power retention with this mode still need a headset trial.

Further tracing resolves the discovery boundary: `FindDevice` itself calls
`EnableEyeFeature(1,1)` again at `0x18000690c`, calls `GetInfo` at
`0x18000691b`, then creates a Tobii API, enumerates URLs, creates a Tobii device,
queries device information and checks firmware-upgrade state. Thus it is not
merely a USB enumeration check. It writes the first output byte from whether
its own error code is zero at `0x180006d1c..0x180006d21`; the second output is
taken from `GetInfo` data. The camera worker checks the first output.
`evidence/eye-find-device-imports.json` records the calls and source hash.

After successful discovery, the Windows firmware-state getter reads a cached
byte from the engine's ready device object. An active state makes
`FindDevice` poll again. Its sleep budget starts at 20 in the DLL image
and is shared across calls. In replay, the first active-to-idle transition
requested a one-second sleep. When the remaining budget ran out, discovery
still reported the device available. A getter failure on the initial read
also preserved availability. The Linux USB property `/fw/upgradeprotocolversion`
identifies a protocol version. A corresponding live source for the Windows
activity flag still needs verification. Cached getter and discovery replay

## Run this diagnostic in a regular host terminal

The following helper uses only Python's standard library and discovers
matching nodes from sysfs. It never sends a write or ioctl, collects no serial
strings, and records only report counts, lengths and the first three header
bytes. It deliberately omits trailing challenge bytes and image data.

Default mode inspects sysfs only:

```bash
python3 tools/host_probe.py \
  --output "$HOME"/vive-host-descriptors.json
```

To also perform at most two seconds of read-only HID input capture:

```bash
python3 tools/host_probe.py \
  --read-hid \
  --output "$HOME"/vive-host-hid.json
```

Each output must be a new filename; files are created with owner-only mode0600.
Permission errors are recorded in JSON rather than automatically using root or
changing udev rules. Reading input may compete with another reader, so perform
the bounded test while tracking applications are closed. This helper does not
reset the headset, detach drivers, set feature reports, or modify firmware.

Interpretation:

- `tobii_camera_present=true`: proceed to inspect camera descriptors and
  validate the narrow ReVision firmware profile before live capture.
- HTC HID exists and `status_03d02c>0`: the known status prefix arrives; this
  narrows investigation to the verified initialization/response sequence.
- HTC HID exists but no reports arrive: this is not proof of hardware failure;
  the original initial query/power request may be necessary, or another process
  may own the stream.
- Access denied: resolve the specific host device permission separately; do
  not misdiagnose it as an absent camera.

The host-side initial request and keepalive sender are now implemented as an
experimental control attempt; see `hid-control-transport.md`. The next hardware
milestone is to validate that sender by before/after USB enumeration and actual images. It must not report tracking success merely
because a USB write returned successfully.

## CRC convention resolved against the supplied runtime

`src/sranipal_linux/eye_hid.py` now provides a device-I/O-free status parser and
keepalive encoder. The parser requires a complete 64-byte report with prefix
`03 d0 2c`, extracts status byte61 and nonce bytes62–63, and keeps the nonce out
of its default representation. The encoder requires explicit serial bytes;
it does not infer their encoding or choose among multiple checksum profiles.

The original DLL uses **standard incremental IEEE CRC-32**, equivalent to
`zlib.crc32(nonce, zlib.crc32(serial))`. This conclusion is source-bound:

- The 256-entry table at RVA `0x2b7d0` exactly matches reflected polynomial
  `0xedb88320` (table SHA-256 recorded in the evidence).
- The inline serial pass at VA `0x180008f8b` starts at `0xffffffff` and
  complements its result at `0x180008fc1`.
- Helper `0x1800014f0` complements the supplied accumulator at entry and exit.
- Caller `0x18000948a..0x180009499` supplies the two-byte nonce and serial CRC.

`tools/verify_eye_hid_source.py` checks the exact source DLL hash, relevant
instruction bytes, table identity, and a translated mathematical CRC loop.
Its results are in `evidence/eye-hid-source-verification.json`. This is static
PE verification, not execution of the vendor DLL or REA decompiler Evidence.

Six additional offline tests check CRC vectors, incremental chaining, feature
report packing, strict status framing and malformed inputs. **No feature report
has been transmitted**, and successful byte construction does not prove camera
startup. The existing host diagnostic remains the next live-evidence step.

The Linux hidraw control boundary is now implemented in `hid_control.py`; see
`hid-control-transport.md` for observation and experimental response modes. It
has only mock tests, no live verification. The host-probe result is still needed.

The initial request assembly has now been checked in isolation with two source-stack canaries. Initialized fields match; report bytes13–59 are unspecified in the original fragment and explicitly zeroed by the Linux builder. This is not a full-packet bit-identity claim or evidence of cold-start success. See `evidence/eye-hid-status-request-verification.json`.
## Read-only candidate selection

The experimental eye launcher accepts `--device auto` to select a single
sysfs candidate matching the known Tobii USB ID. With multiple candidates,
`--device-sysfs` selects an exact USB sysfs name; otherwise discovery refuses
ambiguity. `--hid-node auto` similarly requires a single matching HTC control
HID. Both transports recheck their device identities on open. Read-only
discovery can also report an HTC HID's USB ancestor and calculate the common
port prefix and distance to a Tobii candidate. A shared hub does not prove that
the interfaces belong to the same headset, so this relationship is not used
to pair devices automatically. Synthetic sysfs tests cover selection and
ambiguity; physical association and live startup remain unverified.

The supplied systemd eye unit uses `--wake-on-discovery` and a ten-second
`--device-wait`. During discovery it selects a unique HTC status HID (usage
FF00:0001), verifies the open descriptor's USB port and usage, requests
status, and responds to fresh reports. It maintains this exchange during
USB acquisition and tracking. An already enumerated Tobii device can be
opened when no local HTC node is available. Standalone launches can select
the same behavior or specify a particular HID with `--hid-node`.

Once sysfs exposes the eye USB device, the launcher waits on that port for
the device node and its access permissions. On reconnect after streaming,
it checks both the original Tobii port and unit serial. If a HID supplied
the wake exchange, the service checks its port and serial before sending
another status request. These bindings last for the service process.
The connected-host HID trial confirmed Tobii enumeration after 12 responses.
Eye data delivery and the systemd lifecycle still need hardware validation.

For multiple attached headsets, `--device auto --hid-node auto --headset-hub 1-2`
limits both searches to descendants of the chosen USB port. Use the hub path
from the local sysfs inventory. The filter also applies while waiting for
the eye interface to appear and when rediscovering device nodes after a
disconnect. Exact interface selectors can narrow a hub with several matches.
Reconnect still checks the specified Tobii unit serial and HTC HID serial.
Physical grouping is supplied by the operator. A shared external hub can
contain multiple headsets and an ambiguous selection returns an error.

In reconnect mode, disappearance between sysfs discovery and usbfs open,
descriptor read, interface claim, device-information read or ctrl1 clock
read triggers fresh discovery. HTC HID identity and serial reads also report
device disappearance to the supervisor. A failed claim releases the open
descriptor. Permission and busy-interface errors retain their original error
codes, and an ambiguous output transfer is not replayed by this mechanism.

The supplied eye user unit binds recovery to the first streaming device with
`--reconnect-after-streaming`. Its initial automatic selection requires one
matching Tobii USB device. On subsequent sessions it selects the saved port,
verifies it on the opened USB descriptor, and checks the unit-information
serial before authorization. Linux may assign a new device node on that port.
An unresolved owned calibration or an uncertain write ends automatic recovery.
The binding lasts for the service process. Use `--reconnect` with a configured
topology and serial to enforce the identity from the first connection.
