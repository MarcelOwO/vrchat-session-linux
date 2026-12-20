#ifndef SRANIPAL_USB_H
#define SRANIPAL_USB_H
#include <stdint.h>
#include <stddef.h>
#ifdef __cplusplus
extern "C" {
#endif
/* Additive ABI 1; no I/O, driver detach, reset or device commands.
 * Status 0 success,1 pointer/size/capacity,3 panic/poison,5 wrong/closed handle,
 * 10 format,11 ASCII,12 property,13 platform,14 firmware,15 server,
 * 16 invalid transition,17 channel,18 no unused channel,19 descriptor,20 topology.
 * Errors leave state, output and written untouched. Input/output may alias;
 * written must be aligned and disjoint from both. No caller pointer retained.
 * action 1: option 1 ReVision/2 platform, 24..512-byte metadata response ->
 * LE u32 property_count, repeated [u32 key_length,key,u32 value_length,value].
 * action 2: empty ->24-byte metadata request.
 * action 3: option 1 metadata OUT/2 metadata IN (empty input), or 3 channel
 * open/4 channel close (LE u32 channel 0..11) ->8-byte standard USB setup.
 * action 4: validate 18-byte Tobii 2104:020f USB descriptor ->empty output.
 * action 5: 24-byte Linux connection-info record ->ASCII topology, no NUL.
 * Total input <=512, output <=4096. Actual file type/major and opened-device
 * topology comparison belong to the transport; this does not claim device identity. */
int32_t srl_usb_transform(uint32_t action,uint32_t option,const uint8_t *input,size_t input_len,
    uint8_t *output,size_t capacity,size_t *written);
/* Handle created with srl_wire_create(6,0) and retired with srl_wire_close.
 * Actions 0 snapshot,1 query check,2 query begin,3 query complete,4 probe begin,
 * 5 probe complete (option2=legacy/3=ctrl1),6 channel check,7 channel begin,
 * 8 channel complete (option0=closing/1=opening),9 next unused.
 * Begin marks an uncertain attempt; completion must match its kind. There is
 * no retry/reset for uncertain state; close and reacquire from the outer owner.
 * Capacity >=20. Output LE u32 query(0=new/1=unknown/2=complete),
 * probe(0=new/1=unknown/2=legacy/3=ctrl1),open_mask,busy_mask,result(channel for9).
 * Metadata queries and probes require all channels closed. Failed completion
 * does not declare a channel reusable. Per-handle calls serialize; a call
 * already holding state may finish after close. No device operation is performed. */
int32_t srl_usb_startup(uint64_t handle,uint32_t action,uint32_t channel,uint32_t option,
    uint8_t *output,size_t capacity,size_t *written);
#ifdef __cplusplus
}
#endif
#endif
