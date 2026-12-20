#ifndef SRANIPAL_CALLBACK_HUB_H
#define SRANIPAL_CALLBACK_HUB_H
#include <stddef.h>
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif

/* ABI 1. Return 0 for success, 1 for invalid arguments, 3 for internal
 * failure, 4 for resource exhaustion, 5 for retired/unknown handles and
 * 6 for peer protocol or socket errors. Close is idempotent. */
typedef struct {
    const uint8_t *data; /* NULL permitted for a zero-length field */
    size_t len;
} SrlCallbackField;

typedef int32_t (*SrlCallbackReady)(void *user_data);

uint32_t srl_callback_abi_version(void);
int32_t srl_callback_create(int32_t kind, uint64_t *handle);
int32_t srl_callback_invalidate(uint64_t handle);
int32_t srl_callback_close(uint64_t handle);
/* Caller-owned fields must stay readable through return. The hub copies a
 * validated publication once and shares it across subscribers. */
int32_t srl_callback_publish(uint64_t handle, const SrlCallbackField *fields,
                             size_t count);
/* Serve one subscriber synchronously. Caller owns the FD and must keep it
 * open and exclusively available for stream I/O until return. Invalidate
 * drops queued frames; close retires the hub, waking its subscribers.
 * Optional ready(user_data) runs before a candidate is sent, outside locks.
 * Returning zero drops that candidate for this peer. No pointers or FDs
 * supplied by the caller are retained after the serving call returns. */
int32_t srl_callback_serve(uint64_t handle, int32_t fd, SrlCallbackReady ready,
                           void *user_data);
#ifdef __cplusplus
}
#endif
#endif
