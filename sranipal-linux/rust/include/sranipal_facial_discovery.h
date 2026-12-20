#ifndef SRANIPAL_FACIAL_DISCOVERY_H
#define SRANIPAL_FACIAL_DISCOVERY_H
#include "sranipal_usb_io.h"
#ifdef __cplusplus
extern "C" {
#endif
/* Linux x86-64 ABI1; no retained pointers. Response aligned/disjoint from all
 * buffers; no concurrent mutation. ABI errors1 and panic3 leave Response intact.
 * Native errors>=10 clear Response except errno; output bytes stay unchanged.
 * Errors10 invalid/bounds,12 I/O errno,14 changed identity,21 not found,
 * 22 ambiguous,23 no confirmed format,24 original interface missing.
 * Candidate record: seven NUL-separated UTF8 fields, no trailing NUL, <=20000:
 * node,absolute interface,USB ID(empty=None),name,index('-'=None),serial hex
 * ('-'=None),absolute sysfs root. Index u32, names<=256 bytes, paths<=4096,
 * serial<=4096 bytes. Node must be /dev/video plus 1..32 decimal digits.
 * Camera packet: u32 count<=1024, then (u32 priority,u32 record length,record).
 * All encoded integers little-endian. Packet <=32MiB, no trailing bytes.
 */
uint32_t srl_facial_discovery_abi_version(void);
/* Pure ioctl constant, compare with installed VIDIOC_TRY_FMT. */
uint64_t srl_facial_probe_ioctl(void);
/* Root UTF8<=4096. Reads only sysfs, opens no video node. Names/entries bounded;
 * no capture or sensor settings. Output camera packet. If capacity is short,
 * status6 and Response.written=required size, output unchanged. Each call is a
 * new observation; callers must not assume snapshots remain identical. Root
 * missing class/video4linux returns empty; permission errors propagate.
 */
int32_t srl_facial_discover(const uint8_t *root,size_t length,uint8_t *output,
    size_t capacity,srl_usb_io_response *response);
/* Pure action0 fingerprint:64 ASCII SHA256 hex of compact ensure_ascii JSON
 * [interface,USB-or-null,name,index-or-null,serial-hex-or-null]. Action1 source
 * preference: Response.flags1/value rank0 or1; flags0 means not a candidate.
 * Input/output can alias. Never reads sysfs or opens a device. */
int32_t srl_facial_metadata(uint32_t action,const uint8_t *record,size_t length,
    uint8_t *output,size_t capacity,srl_usb_io_response *response);
/* Explicit read-only probe. Opens O_RDONLY|O_NONBLOCK|O_CLOEXEC|O_NOFOLLOW,
 * rechecks fd identity, QUERYCAP and TRY_FMT(400x400 progressive YUYV), closes.
 * No S_FMT, mappings, queues, UVC or streaming. flags1/value0 or1 gives known
 * compatibility; flags0 is ENOTTY/TRY_FMT unavailable. EINVAL=>known false.
 * Other errors propagate. No failed close retry; kernel bounds ioctl latency.
 */
int32_t srl_facial_probe(const uint8_t *record,size_t length,srl_usb_io_response *response);
/* Mode0 unique preferred,1 explicit node(selector UTF8),2 auto(flags1 requires
 * confirmed format),3 reconnect(selector original record). Selector empty for
 * modes0/2. Mode2 and ambiguous reconnect perform explicit read-only probes.
 * Results index the original packet. Preferred exact formats beat unknown
 * formats within the same rank; missing/changed nodes skipped. Permissions,
 * busy and other failures propagate. Ambiguity is never first-match success.
 * Reconnect requires same interface,USB,name and original known index/serial.
 */
int32_t srl_facial_select(const uint8_t *packet,size_t length,uint32_t mode,
    uint32_t flags,const uint8_t *selector,size_t selector_length,srl_usb_io_response *response);
#ifdef __cplusplus
}
#endif
#endif
