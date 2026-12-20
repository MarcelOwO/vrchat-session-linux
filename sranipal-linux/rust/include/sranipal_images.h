#ifndef SRANIPAL_IMAGES_H
#define SRANIPAL_IMAGES_H
#include <stdint.h>
#include <stddef.h>
#ifdef __cplusplus
extern "C" {
#endif
/* Additive numeric ABI 1. Native-owned, bounded two-eye state; no I/O.
 * 0 success, 1 arguments/capacity, 3 panic/poison, 4 allocation/handle exhaustion,
 * 5 closed/unknown handle, 10 eye, 11 pixels, 12 clock, 13 age, 14 pending images,
 * 15 expiry-counter overflow. Caller pointers are not retained.
 * Handles belong to this API, never repeat, and must be closed. Concurrent
 * operations are serialized; an operation already holding state may finish
 * after close. Reset retains age configuration and expiry statistics. */
#define SRL_IMAGES_OUTPUT_BYTES 20080u
int32_t srl_images_create(uint64_t *handle);
int32_t srl_images_close(uint64_t handle);
/* Actions: 1 push, 2 reset, 3 snapshot, 4 configure maximum age.
 * Push input: LE u32 eye (0/1), u32 frame, u64 timestamp, 10000 sampled pixels.
 * Other actions require input_len=0; input may then be NULL.
 * now: finite arrival seconds when freshness enabled; ignored if disabled.
 * Configure uses now as finite positive maximum age and requires no pending eye.
 * Capacity must be >=20080 for every call. Output and written are unchanged on
 * failure, as is image state. Input/output may alias; written must be aligned
 * and disjoint from both. Pointer ranges must be valid, without concurrent writes.
 * Output LE header: u32 previous_frame, u32 pending_mask, u64 expired_count,
 * f64 maximum_age (0 = disabled), u32 disposition, u32 records_mask.
 * Disposition on push: 0 sequence rejected, 1 pending, 2 pair emitted; otherwise 0.
 * Following records, in eye order for bits set in records_mask: u32 eye,
 * u32 frame, u64 source_timestamp, f64 arrival (0 when disabled), 10000 pixels.
 * Push supplies records only for a completed pair; snapshot supplies pending
 * records; reset/configure supply none. Pair frame numbers may differ.
 * Expiry is host policy: age strictly greater than maximum, or backward clock.
 * No device timestamp synchronization or Windows timeout is claimed. */
int32_t srl_images_step(uint64_t handle, uint32_t action, double now,
    const uint8_t *input, size_t input_len, uint8_t *output, size_t capacity, size_t *written);
/* Stateless original sequence gate; output[0]=admitted, output[1]=new previous.
 * pending_mask is 0..3; output must cover two aligned u32 values. */
int32_t srl_images_sequence_gate(uint32_t previous, uint32_t pending_mask,
    uint32_t sequence, uint32_t output[2]);
#ifdef __cplusplus
}
#endif
#endif
