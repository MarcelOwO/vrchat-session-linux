#ifndef SRANIPAL_TIME_SYNC_H
#define SRANIPAL_TIME_SYNC_H
#include <stdint.h>
#include <stddef.h>
#ifdef __cplusplus
extern "C" {
#endif
/* Additive numeric ABI 1. No device I/O, clock reads or scheduling.
 * Status: 0 success; 1 arguments/capacity; 3 panic/poison; 4 allocation/handle
 * exhaustion; 5 closed handle; 10 timestamp bound; 11 non-monotonic sample;
 * 12 sample identity exhaustion; 13 codec format.
 * Handles never repeat, serialize concurrent calls and must be closed.
 * An already-started operation may finish after close. */
#define SRL_TIMESYNC_OUTPUT_BYTES 416u
int32_t srl_timesync_create(uint64_t *handle);
int32_t srl_timesync_close(uint64_t handle);
/* Action 1: three LE u64 microseconds (before, after, device), each <2^62.
 * Action 2: reset. Action 3: snapshot. Both require empty input.
 * Action 4: replay-only offset injection: u8 presence (0/1), LE i64 offset.
 * Capacity >=416 for all actions. Errors leave state/output/written unchanged.
 * Slow (>6000us) samples return success and accepted=0, updating last_sample
 * without changing accepted history or offset. Monotonicity checks the latest
 * accepted sample. Reset keeps only the internal identity counter.
 * Output LE header: u64 revision, i64 offset, u32 flags, u32 history_count,
 * u32 accepted, u32 reserved=0. Flags: bit0 offset, bit1 last, bit2 selected.
 * Then last entry, selected entry, history_count accepted entries oldest-first.
 * Each entry: u64 identity, u64 before, u64 after, u64 device (32 bytes).
 * Absent entries are zero-filled; at most 10 history entries. Identity preserves
 * completion distinction even for repeated equal samples. Caller pointers are
 * never retained. Input/output may alias; written must be aligned and disjoint
 * from both ranges. No concurrent mutation of caller buffers. */
int32_t srl_timesync_step(uint64_t handle,uint32_t action,const uint8_t *input,
    size_t input_len,uint8_t *output,size_t capacity,size_t *written);
/* Atomically apply the wearable age gate to this estimator's offset and its
 * selected sample under the same lock. The sample history is never copied.
 * now_us is monotonic microseconds. has_max_age is 0 (no age limit) or 1
 * (max_age in finite positive seconds). Returns a decision 0=allow,
 * 1=unsynchronized, 2=stale, or a negative error -1=input, -3=panic/poison,
 * -5=closed handle. Leaves the estimator unchanged. */
int32_t srl_timesync_wearable_gate(uint64_t handle, uint64_t now_us,
    uint32_t has_max_age, double max_age);
/* Stateless codecs: 1 legacy request (empty ->22 bytes); 2 legacy reply
 * (22 ->LE u64); 3 ctrl1 reply (8 ->LE u64); 4/5/6 ctrl1/legacy OUT/legacy IN
 * setup (empty ->8 bytes: u8 type,u8 request,LE u16 value,index,length).
 * Capacity >=22. Pointer/error rules as above. No requests are transmitted. */
int32_t srl_tracker_clock_codec(uint32_t kind,const uint8_t *input,size_t input_len,
    uint8_t *output,size_t capacity,size_t *written);
#ifdef __cplusplus
}
#endif
#endif
