#ifndef SRANIPAL_EYE_RECONNECT_H
#define SRANIPAL_EYE_RECONNECT_H
#include <stddef.h>
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif
/* A supervisor owns its first streaming identity, retry count and delay policy.
 * It performs no device I/O. The caller classifies recoverable disconnects
 * and checks the bound identity again at device open and stream startup.
 * create, close, bind and retry return 0 for success; 1 invalid argument,
 * 2 bind attempted twice or in explicit mode, 3 internal error,
 * 4 exhausted native resources, 5 closed handle. Errors preserve outputs.
 * Boolean inputs must be 0 or 1. No input/output pointer is retained.
 */
int32_t srl_eye_reconnect_create(uint32_t learn, uint64_t limit, double interval,
                                 uint64_t *handle);
int32_t srl_eye_reconnect_close(uint64_t handle);
/* Four little-endian u16 lengths, then data for USB port, unit serial,
 * optional HID port, optional HID serial. 0xffff means absent. Port names
 * are nonempty UTF-8 (<=255 bytes), unit serial is nonempty non-NUL ASCII
 * (<=4096 bytes), HID serial is opaque (<=255 bytes). */
int32_t srl_eye_reconnect_bind(uint64_t handle, const uint8_t *input, size_t length);
/* Snapshot: LE u64 scheduled retries, followed by a bind-format identity only
 * if one was learned. Capacity 4877 always suffices. Returns written length,
 * or negative error. Snapshot and binding are serialized with retry and close.
 */
int32_t srl_eye_reconnect_state(uint64_t handle, uint8_t *output, size_t capacity);
/* Positive output delay schedules one retry. Zero means retain the disconnect
 * error. Zero limit means unlimited. Remaining time is optional seconds. */
int32_t srl_eye_reconnect_retry(uint64_t handle, uint32_t has_remaining, double remaining,
                                double *delay);
/* 0 run, 1 stop successfully, 2 stop with no fresh output, 3 deadline
 * expired before recovery, -1 invalid arguments. Stop precedes expiration. */
int32_t srl_eye_reconnect_start(uint32_t stopped, uint32_t require_fresh,
                                uint32_t has_remaining, double remaining);
#ifdef __cplusplus
}
#endif
#endif
