#ifndef SRANIPAL_FILE_CALLBACK_H
#define SRANIPAL_FILE_CALLBACK_H
#include <stddef.h>
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif

/* Report one coherent snapshot on the serving thread. Return 0 to retire
 * this subscriber, 1 if idle, 2 if running, or -1 on application failure.
 * While alive, set *generation to an identity that changes when the module
 * or producer changes. The output pointer is valid only within the call. */
typedef int32_t (*SrlFileCallbackState)(void *user_data, uint64_t *generation);

uint32_t srl_file_callback_abi_version(void);
/* ABI 1. Serve one accepted SUB stream synchronously. Caller retains fd
 * and reserves it for the entire call. dir is a nonempty Linux path without
 * a NUL terminator, with len bytes. kind is a ViveSR camera/predictor module
 * (9, 10, 11, 12, 14, 15). versions lists the enabled facial camera sources
 * in tie-break order (1 = legacy lip, 2 = modern lip), without duplicates.
 * For modules other than camera 9, count may be zero and versions NULL.
 * state is mandatory. No input pointer or descriptor is retained.
 * Returns 0 for orderly completion, 1 for invalid arguments, 3 for internal
 * failure, 4 for resource exhaustion, 6 for a peer error, and 7 if state
 * returned an error or an unknown status. */
int32_t srl_file_callback_serve(int32_t fd, const uint8_t *dir, size_t len,
                                int32_t kind, const int32_t *versions, size_t count,
                                SrlFileCallbackState state, void *user_data);

#ifdef __cplusplus
}
#endif
#endif
