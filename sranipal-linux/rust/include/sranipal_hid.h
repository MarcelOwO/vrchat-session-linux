#ifndef SRANIPAL_HID_H
#define SRANIPAL_HID_H
#include "sranipal_usb_io.h"
#ifdef __cplusplus
extern "C" {
#endif
/* Linux x86-64, ABI1. No caller pointers retained. Response must be aligned and
 * disjoint from input/output; input/output may alias. No concurrent access.
 * Common statuses: 0 success, 1 ABI, 3 panic/poison, 4 ID exhaustion, 5 closed.
 * Pure codec errors 10 bounds,11 report,12 serial,13 descriptor leave outputs
 * unchanged. Driver errors 10 invalid,11 state,12 errno I/O,17 disconnect,
 * 19 read-only replace Response with errno and zero other fields; data intact.
 */
uint32_t srl_hid_abi_version(void);
/* Offline transforms: 1 status ->3 bytes; 2 CRC nonce||serial ->value;
 * 3 keepalive report||serial ->64 bytes; 4 initial request ->64 bytes;
 * 5 predictor option uint8 ->64 bytes; 6 descriptor ->u32 count +u32 page/usage
 * pairs; 7 descriptor tracking feature ->value boolean; 8 valid feature ->value;
 * 9 five Linux ioctl values ->40 bytes. Input <=4096, serial1..1024 without NUL.
 * Option=0 except op5. Capacity checked against actual output, no mutation on
 * failure. Op4/5/9 require empty input. Descriptors are bounded to 4096 bytes.
 */
int32_t srl_hid_transform(uint32_t op,uint32_t option,const uint8_t *input,size_t length,
    uint8_t *output,size_t capacity,srl_usb_io_response *response);
/* Node exactly /dev/hidrawN, max64 bytes. writable0/1; default client choice0.
 * Open validates character device and USB HTC 0bb4:0309. No reports sent.
 * Response.value is the opaque ID. Calls on an owner serialize.
 */
int32_t srl_hid_open(const uint8_t *node,size_t length,uint32_t writable,srl_usb_io_response *response);
/* Close waits for in-flight ioctl, retires even on close error; no retry. */
int32_t srl_hid_close(uint64_t handle,srl_usb_io_response *response);
/* Ops0 state->value,1 descriptor,2 require status usage,3 require tracking
 * feature,4 serial,5 require VIVE Pro at port (input UTF8 expected +NUL+sysfs root),6 read,
 * 7 send64-byte HTC feature,8 read fixed HTC information feature. Only ops5/7
 * take input. Capacity>=4096 for1/6,255 for4,64 for8,0 otherwise. Input<=4352; root<=4096. Op6 finite deadline
 * CLOCK_MONOTONIC seconds; Response.flags1 report/0 timeout. Feature ioctl has
 * kernel-owned timeout. No output retries; output loss stays generic errno.
 */
int32_t srl_hid_call(uint64_t handle,uint32_t op,double deadline,const uint8_t *input,size_t length,
    uint8_t *output,size_t capacity,srl_usb_io_response *response);
/* Worker ABI1. No Python callbacks; caller must retain the library while any
 * worker thread remains. Construction is idle: no I/O or implicit start.
 * Own=1 consumes HID ID on success, moving it into a separate owner cell.
 * Own=0 borrows the original owner; caller must keep it open until stopped.
 * Serial1..1024 non-NUL bytes; request/own strict0/1. All validation before
 * ownership transfer. Response.value is the worker ID.
 * Errors: common ABI/closed statuses above, driver10/11/12/17/19,
 * 20 timeout,21 worker panic. Errors>=10 set Response errno only, data intact.
 */
uint32_t srl_hid_worker_abi_version(void);
int32_t srl_hid_worker_create(uint64_t hid,const uint8_t *serial,size_t length,
    uint32_t request,uint32_t own,srl_usb_io_response *response);
/* Actions:0 snapshot,1 start,2 wait ready,3 check,4 stop and join.
 * Timeout seconds finite0..86400 for2/4, zero otherwise. Snapshot capacity>=2112:
 * LE u32 state(new0,running1,failed2,stopped3),ready,done,started,joined,stop,
 * error_kind,error_errno; then LE u64 valid,ignored,requests,responses and256
 * status counts. Snapshot never waits for transport I/O. Other ops need no
 * output. Stop timeout leaves worker ID and active fd intact for a later wait.
 */
int32_t srl_hid_worker_call(uint64_t worker,uint32_t action,double timeout,
    uint8_t *output,size_t capacity,srl_usb_io_response *response);
/* Idempotent ID retirement and stop request, NOT proof of termination. Running
 * worker retains transport until active I/O returns and cleanup finishes. Use
 * successful stop+join before close when confirmed termination is required.
 */
int32_t srl_hid_worker_close(uint64_t worker);
#ifdef __cplusplus
}
#endif
#endif
