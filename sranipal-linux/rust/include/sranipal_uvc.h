#ifndef SRANIPAL_UVC_H
#define SRANIPAL_UVC_H
#include "sranipal_usb_io.h"
#ifdef __cplusplus
extern "C" {
#endif
/* Pure codecs and scripted replay only; never open a device. The native live
 * transaction is srl_v4l2_start_facial in sranipal_v4l2.h. No pointers retained.
 * Response must be aligned/disjoint; input/output may alias. No concurrent
 * buffer mutation. On failure both output and Response remain unchanged.
 * Status0 success,1 ABI/short capacity,3 panic,10 bounds,11 descriptor,
 * 12 selection,13 report/script exhaustion. All integers little endian.
 */
uint32_t srl_uvc_abi_version(void);
/* Exactly four aligned u64: UVCIOC_CTRL_QUERY,sizeof(struct uvc_xu_control_query),
 * offsetof(size),offsetof(data). No I/O. */
int32_t srl_uvc_io_layout(uint64_t *output,size_t count);
/* Actions1 parse descriptors,2 select; input <=1MiB. Option0 for1; for2,
 * configuration low8, interface bits8..15 only if bit16 set. Parsed result:
 * u32 count then units; selected result one unit. Unit: u32 configuration,
 * interface,alternate,unit; GUID16; u32 controls_size; control bytes.
 * Actions3 setup(11 concatenated reports),4 release,5 packing query,6 switch:
 * option=report length17..65536, input empty except6 (one byte,0 or1).
 */
int32_t srl_uvc_transform(uint32_t action,uint32_t option,const uint8_t *input,
    size_t length,uint8_t *output,size_t capacity,srl_usb_io_response *response);
/* Request2..65536 bytes; each script record signed i32 status + length updated
 * bytes. Counts <=2048 each, combined script storage <=32MiB. Flags bit0 lower
 * helper HRESULT retries,bit1 input transcript. Script exhaustion is an error.
 * Result: i32 status,write_status; u32 outer_write_calls,outer_read_calls,
 * last_marker,wait_count,physical_write_calls,physical_read_calls; final report;
 * optional transcript records (u32 write bool,input report). Waits are counted,
 * never slept. This HRESULT model never translates or retries Linux errno.
 */
int32_t srl_uvc_replay(const uint8_t *request,size_t length,const uint8_t *writes,
    size_t write_count,const uint8_t *reads,size_t read_count,uint32_t flags,
    uint8_t *output,size_t capacity,srl_usb_io_response *response);
#ifdef __cplusplus
}
#endif
#endif
