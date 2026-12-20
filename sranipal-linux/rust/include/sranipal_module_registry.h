#ifndef SRANIPAL_MODULE_REGISTRY_H
#define SRANIPAL_MODULE_REGISTRY_H
#include <stddef.h>
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif
/* One registry owns one host's logical context across client connections.
 * Calls including close are serialized. Tokens are never reused in this
 * process. The caller owns the token and may close it repeatedly.
 * ABI result: 0 success, 1 invalid argument, 2 buffer too small, 3 internal
 * failure, 4 resource exhaustion, 5 closed/unknown handle (except close).
 * Pointers are caller-owned, writable, naturally aligned and never retained. */
typedef struct {
    int32_t status;       /* SDK status, independent of the ABI result */
    int32_t module;       /* INT32_MIN unless CREATE_MODULE succeeded */
    uint64_t revision;    /* registry revision after this operation */
} SrlRegistryResult;
enum SrlRegistryOperation {
    SRL_REGISTRY_CREATE_CONTEXT = 1,
    SRL_REGISTRY_DESTROY_CONTEXT = 2,
    SRL_REGISTRY_CREATE_MODULE = 3, /* a = signed module kind */
    SRL_REGISTRY_MODULE_COMMAND = 4, /* a = handle, b = command 11..15, pid */
    SRL_REGISTRY_LINK = 5 /* a = source, b = destination, c = mode -1/0/1 */
};
uint32_t srl_registry_abi_version(void);
int32_t srl_registry_create(uint64_t *handle);
int32_t srl_registry_close(uint64_t handle);
int32_t srl_registry_apply(uint64_t handle, uint32_t op, int32_t a, int32_t b,
                           int32_t c, uint32_t pid, SrlRegistryResult *out);
/* ABI version 2 atomic little-endian snapshot without padding. In order:
 * u64 revision, u64 read revision, u64 output epoch, u32 active (0/1), u32 module count,
 * u32 link count, u32 generation count. For each module in handle order:
 * i32 kind, i32 handle, u32 state (created=0 through released=4), u32 owner
 * count, then one u32 per PID. Links are pairs of i32 handles. Generations
 * are i32 kind + u64 generation. Read revision excludes changes limited to
 * the PID owner set of an already-running module. Destroyed kinds retain their entries until
 * context reset. PIDs, links and generations are in ascending order.
 * Query with (NULL,0) for required byte count. A short non-null buffer returns
 * 2, updates *needed and leaves output untouched; callers may resize and retry.
 * The output and needed ranges must be disjoint. Other errors preserve outputs. */
int32_t srl_registry_snapshot(uint64_t handle, uint8_t *output, size_t capacity,
                              size_t *needed);
#ifdef __cplusplus
}
#endif
#endif
