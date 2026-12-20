# Linux HTC control transport

`src/sranipal_linux/hid_control.py` implements the Linux hidraw boundary for
the source-derived eye keepalive codec. The connected-host trial below exercised the status and keepalive exchange.
It is separate from the Tobii bulk image protocol and from tracking inference.

The implementation verifies the opened file descriptor using `HIDIOCGRAWINFO`:
USB bus type3, vendor0bb4, product0309. It accepts an explicit `/dev/hidrawN`
path, forbids symlink following, checks character-device type, and closes the
descriptor on identity-check failure. Device numbers must come from current
discovery because device names can change.

Observation mode opens read-only and sends no reports. Response mode opens
read/write and requires explicit serial bytes from a file or from the verified
HID's ASCII unique string. It responds only to complete,
freshly received 64-byte `03 d0 2c` status reports, using the original-runtime
CRC convention. Responses are rate-limited to at most one per500ms. The loop
has a monotonic read deadline and report count cap; the feature ioctl itself
uses the kernel driver's timeout, so the seconds setting is not a hard bound
on a blocked kernel feature transfer. Any feature-send error stops the loop;
there is no fallback packet or automatic retry.

Report payloads, serial bytes and nonces are not retained in the JSON output.
Results contain input/response counts, error phases and errno values, and
before/after presence of the reference Tobii USB ID. Every result declares
`tracking_verified=false`. A completed feature ioctl shows a transport-level
result only; it does not establish firmware acceptance, camera startup, or
availability of calibrated eye data.

## Host usage

First run the read-only `tools/host_probe.py` described in `eye-startup.md`.
Use the matching node from its fresh `htc_hid` list. From the project directory,
an observation-only control run is:

```sh
PYTHONPATH=src python3 -m sranipal_linux.hid_control \
  --node /dev/hidrawN --seconds 2 --output /path/to/new-control-observation.json
```

Replace the placeholder node and output path. The default `--node auto` can
select the device instead when exactly one matching HID exists. This mode adds a read-only device
identity ioctl to the bounded input read. It differs from `host_probe.py`,
which performs no ioctl at all.

After verifying the exact HID serial encoding, the experimental response mode
is:

```sh
PYTHONPATH=src python3 -m sranipal_linux.hid_control \
  --node /dev/hidrawN --seconds 10 --respond \
  --serial-file /path/to/exact-hid-serial-bytes \
  --output /path/to/new-control-response.json
```

The serial file contains the exact bytes used for CRC, with an optional single
LF or CRLF terminator. The program does not guess encoding, substitute another
device's serial, or log the serial. All result files must be new and are created
with owner-only permissions. No firmware image uploads, resets or driver
detaches are implemented.

## Experimental initial request and automatic serial mode

The original initial command0x2978 assembly establishes the header and report
bytes4 and12 as1. A bounded initial request is now available with
`--request-status`. Its unspecified payload bytes are explicitly zeroed in
the Linux version. The original assembly copied source-stack contents into
those positions, so full64-byte identity is neither promised nor desirable.
`evidence/eye-hid-status-request-verification.json` records two isolated
assembly runs with different stack canaries: the initialized fields match and
report bytes13–59 retain unspecified canary data. No device call occurs in
that source verification. The effect on a cold eye chip remains unverified.

For a concrete regular-host-terminal startup attempt from this directory:

```sh
PYTHONPATH=src python3 -m sranipal_linux.hid_control \
  --request-status --respond --device-serial --seconds 10 --max-reports 4096 \
  --output ../eye-startup-attempt.json
```

This selects exactly one matching HTC control interface, verifies its opened
descriptor, reads its ASCII HID unique string without logging or case/hex
conversion, sends one initial request, and responds to valid status reports
at most twice per second. Serial truncation, missing/non-ASCII serials, ambiguous
device selection and transport errors stop the attempt. Reading the kernel
HID unique string follows the public HID-serial route; parity with the vendor's
selected serial still requires device acceptance/capture evidence.

The JSON distinguishes `status_requests_sent`, `keepalive_responses_sent`,
status-code counts and before/after Tobii enumeration. Even completed writes
and USB enumeration do not establish working camera images or calibrated gaze;
`tracking_verified` remains false. The normal loop deadline does not override
a kernel-blocked ioctl timeout. In the connected-host trial, one status
request and 12 keepalive responses were followed by Tobii USB enumeration.
The service worker owns the opened HTC descriptor and closes it after its last
HID operation. If shutdown times out during a kernel call, the worker retains
the descriptor until the call returns.

## Verification

Mock-only tests cover device identity, read-only mode, exact feature report
packing, incomplete kernel results, rate limiting, disconnect evidence, bounds,
and refusal to overwrite an existing output before opening a device. One test
compiles an independent small C program against the host's `linux/hidraw.h` to
check ioctl numbers. Additional cases cover initial-request order/failure,
automatic selection, serial retrieval and malformed/truncated serials. No test
opens or writes a physical headset.

The ioctl definitions were checked against the installed Linux headers and
the [Linux hidraw implementation](https://github.com/torvalds/linux/blob/master/drivers/hid/hidraw.c).
The feature report includes the report ID as its first byte. Static HTC CRC
and packet-packing evidence is recorded separately in `eye-startup.md` and
`evidence/eye-hid-source-verification.json`.

`hid_keepalive.py` extends the same explicit response behavior to a background
worker for the eye service. It uses only freshly received valid status reports,
limits responses to one every 500 ms, stops on read/send errors and does not
retry. The launcher starts it only when an explicit HID node is supplied; the
initial status request is separately selected. A kernel-blocked feature ioctl
can prevent timely shutdown, in which case the handle remains owned by the
worker rather than being closed underneath it. A six-second host trial observed one status request, 12 successful keepalive sends
and a transition from absent to enumerated Tobii USB. Predictor-generated
tracking status is a separate write on the verified control HID, gated by the
active predictor and its timer. See [predictor status](eye-kernel-reference.md).
