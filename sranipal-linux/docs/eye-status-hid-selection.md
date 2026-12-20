# Eye status HID candidate inspection

The analyzed `USBDevConnectDLL.dll` has SHA-256
`d570fad4aadefc83a4c6202df417864ecb2a6105d193ed653dc4b9d9abfe1be0`.
REA pseudocode for `SetEyeStatus` is evidence
`ev_6da2ed7a231d1311d056ee23562d805b75a47351b1e3cc360461bec5519e94aa`;
the enumeration helper is `ev_3a9b45d8f4c126ae7b02e9d63f6d599c127fd3519e1f25b0ade287fa4928105f`.
These are static analyses, not live device observations.

Inspection of key initializers at `0x180001060`–`0x1800012e6` and the
config construction at `0x180001ae0`–`0x180001cfb` maps the strings to
`VendorID=0BB4`, `ProductID=0309`, `Usage=0001`, `UsagePage=FF00`,
`ProductName=VIVE Pro`, `DeviceName=VIVE Pro#1`, and `ReportID=4`.
The enumeration helper checks the configured usage and usage page; their
candidate comparisons are at `0x1800043ed`–`0x1800043fa` and
`0x180004527`–`0x180004534` respectively. The Windows eye power probe
compares the USB product string with `VIVE Pro`. The string `VIVE Pro#1`
names an internal Windows profile. Original driver probe

`discover_eye_status_hid` checks the exact product string on the nearest
HTC USB parent and parses `report_descriptor` for application collection
`(0xff00, 1)`. Other products with the same IDs remain visible in the broad
diagnostic inventory. For a node selected automatically, the eye service
rechecks the product, physical USB port and collection on the opened hidraw
descriptor before its first status request. The passive HID trial applies
these checks before listening. The same opened-device checks apply to
`--hid-node auto` without a port selector and to the `hid_control`
diagnostic's automatic selection. When a kernel exposes the report descriptor
only through hidraw, these paths can try one unambiguous HTC candidate and
verify it through its file descriptor. The reconnect-after-streaming path
requires the status collection during discovery.
Before enabling prediction status output, the service can also call
`LinuxHid.require_tracking_status_report()` on the open file descriptor. It
checks the Feature fields for report ID 4 across the interface, requires a
single FF00:0001 application to own the 504 payload bits, and verifies that
the bits carrying the command and status value are data fields. Report ID 4
occupies the additional byte at the beginning of the 64-byte hidraw buffer.
Input and Output fields have separate report offsets. See sections 6.2.2.5
and 6.2.2.7 of the [USB HID class specification](https://www.usb.org/sites/default/files/hid1_11.pdf).

On 2026-11-13 the kernel exposed a 71-byte descriptor for HTC VIVE Pro
(`0bb4:0309`). The descriptor SHA-256
was `61dffa2283d7081b1b3152d56127118a0dbe6884267f06fdfb4a79710051563d`.
Its FF00:0001 application declares report ID 4 as a Feature with 63
eight-bit data fields. The descriptor came from a read-only sysfs inspection.
Prediction-status delivery and its physical effect still require a live test.

The native SDK can query headset identity before initialization when
`SRANIPAL_LINUX_HID_NODE` names the selected HTC control hidraw node.
The supplied SRanipal.dll export (RVA 0x7230) tests for classification 2.
Its classifier (0x4080) prepares the 64-byte feature buffer with report ID 4
and bytes 87 29 hex, calls HidD_GetFeature at 0x468d, and copies the response
from offset 4. The comparison at 0x4806 reads byte 18 of that copy, which is
byte 22 of the complete report. Only value 1 selects classification 2.

The Linux implementation opens the selected node read-only, checks its USB
identity and reads report 4 with HIDIOCGFEATURE. Automatic discovery looks
for HTC `0bb4:0309`, HID application
collection `FF00:0001` and the exact USB product name `VIVE Pro`. Both Windows
SDK builds use a case-sensitive comparison, and the saved headset inventory
contains that product name. SDK comparison ·
USB inventory

The SDK can enumerate through hidapi-hidraw 0.13 or newer. With no result
from hidapi, it checks sysfs for the USB product and report descriptor. An
automatically selected candidate is checked again on the opened character device before
the SDK reads report 4. Multiple matching collections on one node count as
one candidate. Distinct matching nodes require an explicit choice. With
an unavailable node or a failed or incomplete feature read, default detection
consults the running producer and can also use a fresh eye frame. Set
`SRANIPAL_LINUX_HID_NODE=auto` to require device detection, or `frame` to
disable HID access for a replay. The wrapped-syscall test covers all 256 discriminator values. Linux
hidraw GET_FEATURE and the Windows HID call still need comparison on the
physical interface, including report selection and returned length.
