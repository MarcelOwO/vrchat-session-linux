#ifndef SRANIPAL_USB_IO_H
#define SRANIPAL_USB_IO_H
#include <stdint.h>
#include <stddef.h>
#ifdef __cplusplus
extern "C" {
#endif
/* Linux x86-64 only. No caller pointers retained. All owners serialize calls.
 * Status 0 success; 1 invalid ABI; 3 panic/poison; 4 handle exhaustion;
 * 5 closed handle; 10 invalid input/identity; 11 invalid state; 12 errno I/O;
 * 13 deadline before submission; 14 legacy clock not submitted; 15 short OUT;
 * 16 protocol; 17 disconnected during input/acquisition; 18 node missing;
 * 19 node permission denied. Uncertain OUT errors remain 12, not 17.
 * Errors >=10 zero Response except errno; output data stays unchanged.
 * ABI/handle errors leave outputs unchanged. Never replay uncertain OUTs.
 */
typedef struct {int32_t error_number;uint32_t flags;uint64_t value;size_t written;} srl_usb_io_response;
uint32_t srl_usb_io_abi_version(void);
/* Profile 1 revision, 2 platform-service; exact /dev/bus/usb/BBB/DDD path.
 * Optional topology string; lengths <=64. Response.value receives opaque ID.
 * Open claims interface 0 after descriptor/type/port checks. No detach/reset.
 */
int32_t srl_usb_io_open(uint32_t profile,const uint8_t *node,size_t node_len,
    const uint8_t *topology,size_t topology_len,srl_usb_io_response *response);
/* Idempotent; waits for active call, retires pending transfers before freeing. */
int32_t srl_usb_io_close(uint64_t handle);
/* Ops 0 status, 1 read info, 2 query info, 3 ctrl1 clock, 4 legacy clock,
 * 5 probe, 6 open channel, 7 close channel, 8 next unused, 9 read, 10 write,
 * 11 ABI layout (no owner/I/O), 12 timed ctrl1 sample, 13 timed legacy sample.
 * Option: channel for 6/7, read bound 1..1MiB
 * for 9, zero otherwise. Deadline CLOCK_MONOTONIC seconds, finite for I/O.
 * Input only for 10, nonempty <=1MiB. Minimum output capacity 40 for 0,
 * 512 for 1/2, option for 9, 128 for 11, 24 for 12/13, zero otherwise. Checked before I/O.
 * Response must be aligned and disjoint from both data regions. Data regions
 * may alias. No concurrent caller buffer access. Null data only at length 0.
 * Op0 output: LE u32 query/probe/open-mask/busy-mask, LE u64 queue transfers,
 * bytes/timeouts; flags bit0 device open, bit1 queued. Queue depth4/bytes16384.
 * Op9 flags1 data (even empty), flags0 timeout. written is data length.
 * Ops3/4 value timestamp, 5 method2 legacy/3 ctrl1, 8 channel, 10 byte count.
 * Op11: 16 LE u64 sizes/offsets/ioctls in sranipal_usb::abi::layout order.
 * Ops12/13: three LE u64 microsecond timestamps: host before, host after,
 * device. Host values use CLOCK_MONOTONIC and bracket the full selected exchange.
 */
int32_t srl_usb_io_call(uint64_t handle,uint32_t op,uint32_t option,double deadline,
    const uint8_t *input,size_t input_len,uint8_t *output,size_t capacity,
    srl_usb_io_response *response);
#ifdef __cplusplus
}
#endif
#endif
