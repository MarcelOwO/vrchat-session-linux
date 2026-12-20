#ifndef SRANIPAL_V4L2_H
#define SRANIPAL_V4L2_H
#include "sranipal_usb_io.h"
#ifdef __cplusplus
extern "C" {
#endif
/* Linux x86-64 ABI1. No pointers retained. Response aligned and disjoint.
 * Common statuses0 success,1 ABI,3 panic/poison,4 exhausted IDs,5 closed.
 * Driver errors10 invalid,11 state,12 errno I/O,13 format/frame/poll,
 * 14 discovery identity changed,15 sensor exchange,16 UVC errno,
 * 17 packing query (fatal; no implicit reconnect),20 frame wait timeout. Errors>=10 set Response
 * errno and clear other fields; output data stays intact on any failure.
 */
uint32_t srl_v4l2_abi_version(void);
/* Offline constants: QUERYCAP,S_FMT,REQBUFS,QUERYBUF,QBUF,DQBUF,STREAMON,
 * STREAMOFF,G_PARM. Exactly nine aligned u64 values; no device operations. */
int32_t srl_v4l2_ioctls(uint64_t *output,size_t count);
/* Seven NUL-separated UTF8 fields, no trailing NUL, <=20000 bytes: /dev/videoN,
 * absolute sysfs interface, USB ID(empty=None), name, index('-'=None), serial
 * hex('-'=None), absolute sysfs root. Checks char device, opened major/minor
 * interface, index, USB ancestor/identity and optional serial, then QUERYCAP.
 * No format, buffers, stream or sensor changes. Response.value=opaque owner.
 */
int32_t srl_v4l2_open(const uint8_t *input,size_t length,srl_usb_io_response *response);
/* Ops0 snapshot80,1 borrow fd,2 prepare,3 start,4 read320032,5 stop,
 * 6 release mappings,7 reported FPS,8 sensor snapshot96. Timeout0 except op4 finite(0,86400].
 * Owners serialize calls, including close. op1 borrows only for legacy sensor
 * controls; caller must exclude capture/close while borrowing, never close or
 * reconfigure the fd or use it for capture. After native sensor initialization,
 * ops1,2,3,5,6 are rejected; use close for the complete managed teardown.
 * Snapshot: LE u32 state(open0,prepared1,streaming2,stopped3,failed4,closed5),
 * streaming,stride,map_count,next_sequence,has_last,last_driver_sequence,0;
 * u64 damaged,short,missing,superseded,discontinuities; f64 age_ms(NaN=unknown).
 * Read: LE u32 sequence,device_sequence; u64 host_ns,device_ns;
 * u32 has_device_timestamp,source(unknown0,end-of-frame1,start-of-exposure2);
 * then320000 owned image bytes, row padding removed, otherwise unmodified.
 * Timeouts retain the stream. Fatal frame/requeue errors require recreation.
 * If stop fails, op6 retains fd/mappings for borrowed sensor cleanup; final
 * close retires fd before unmapping. No fd is retired by op5 or op6.
 * op7 Response.flags1,value=f64 FPS bits; flags0 unavailable. Never sets rate.
 * op8: twenty u32: managed,unit,length,registers_done,operation,argument,
 * has_packing,swap_halves,has_start,last_marker,start_writes,start_reads,
 * primary_kind,primary_errno,cleanup_kind,cleanup_errno,error_operation,
 * error_argument,0,0; u64 ioctl_queries,waits. Operations idle0,negotiate1,
 * register2,packing3,enable4,disable5,release6,prepare7,start_capture8.
 * Argument register address for2/6,
 * sensor-bool for1,wait-bool for4/5. The first error stage survives cleanup.
 */
int32_t srl_v4l2_call(uint64_t owner,uint32_t op,double timeout,uint8_t *output,
    size_t capacity,srl_usb_io_response *response);
/* Initialize once from open state. Flags configure1,enable-only2,packing4;
 * configure takes precedence over enable-only. Rechecks opened identity and
 * extension GUID/configuration before negotiating GET_LEN/GET_INFO. Configure
 * and enable-only require 0bb4:0321 and report length64/384. Packing negotiates
 * independently. Native owner runs controls and capture without callbacks.
 * Failed initialization closes all resources, records primary/cleanup errors,
 * preserves op8 diagnostics; caller must still close to retire the owner ID.
 * Stream switches accept successful replies without completion marker, while
 * register/mode exchanges require it. Linux errno is immediate, never retried.
 */
int32_t srl_v4l2_start_facial(uint64_t owner,uint32_t flags,srl_usb_io_response *response);
/* Stop/unmap/close once, complete all cleanup and return first error. If stop
 * failed, fd is retired before unmapping. Close waits for active read/control;
 * failed syscalls are not retried. No restart on the same owner after stop. */
int32_t srl_v4l2_close(uint64_t owner,srl_usb_io_response *response);
#ifdef __cplusplus
}
#endif
#endif
