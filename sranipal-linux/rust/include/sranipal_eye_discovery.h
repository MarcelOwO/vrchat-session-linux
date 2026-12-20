#ifndef SRANIPAL_EYE_DISCOVERY_H
#define SRANIPAL_EYE_DISCOVERY_H
#include "sranipal_usb_io.h"
#ifdef __cplusplus
extern "C" {
#endif
/* Linux x86-64 ABI version 1. No device opens. Response must be aligned,
 * writable and disjoint from each data buffer. No concurrent buffer access.
 * Status 0 success; 1 malformed ABI/packet; 3 panic; 6 capacity short;
 * 7 visitor stopped; 10 invalid topology; 12 filesystem I/O (Response.errno);
 * 21 missing; 22 ambiguous (Response.value = count); 23 inventory limit.
 * ABI errors leave response and output untouched. Other errors leave output
 * bytes untouched. An absent class or removed row yields an empty scan. A
 * persistent invalid eye USB address yields status 12 with EINVAL; access
 * errors retain the filesystem errno. No pointers retained. All integers in packets are LE.
 */
uint32_t srl_eye_discovery_abi_version(void);
typedef int32_t (*srl_eye_inventory_visitor)(const uint8_t *row,size_t length,void *context);
/* Kind 1 USB, 2 control HID, 3 status HID: root is sysfs. Kind 4 unscoped
 * control nodes: root is class/hidraw. Root uses Unix filesystem bytes,
 * <=4096 bytes, no NUL. One scan, <=4096 entries. Each row consists of fields
 * (u32 byte length, UTF8 bytes). USB: sysfs name,node,topology. HID: node,USB
 * topology. Unscoped: node. Visit is synchronous on the calling thread;
 * copy row before returning. Return nonzero to stop enumeration. No unwind
 * across the ABI. Response.value counts visitor calls that returned zero.
 */
int32_t srl_eye_inventory(uint32_t kind,const uint8_t *root,size_t length,
    srl_eye_inventory_visitor visit,void *context,srl_usb_io_response *response);
/* Kind 1 USB or 2 HID. Packet = exact selector and hub (each a field or
 * length UINT32_MAX for absent), u32 count <=4096, then that many rows as
 * above. Limit 32MiB total. Response.value indexes the original packet. */
int32_t srl_eye_select(uint32_t kind,const uint8_t *packet,size_t length,
    srl_usb_io_response *response);
/* Op1 verifies raw UTF8 hub selector. Op2 input is two topology fields; a
 * common ancestor sets flags=1, value=distance and output=raw ASCII prefix.
 * Op3 input is a resolved device path (Unix bytes <=4096); returns the
 * nearest verified HTC USB ancestor name using flags=1. Op4 also requires
 * its exact VIVE Pro product name. No match: flags=0.
 * Short buffer: status6, written=required. Input/output may overlap. */
int32_t srl_eye_topology(uint32_t op,const uint8_t *input,size_t length,
    uint8_t *output,size_t capacity,srl_usb_io_response *response);
#ifdef __cplusplus
}
#endif
#endif
