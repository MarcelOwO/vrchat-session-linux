#ifndef SRANIPAL_WIRE_H
#define SRANIPAL_WIRE_H
#include <stddef.h>
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif
/* Pure-byte migration ABI. No device operations, retries, or retained caller
 * pointers. Handles are scoped to this wire API, monotonically assigned and
 * never reused; do not mix with srl_model handles. Calls on a handle serialize.
 * Close rejects future lookups; a call already holding the state may finish.
 * Status 0 success, 1 invalid argument/capacity/time, 2 invalid framing/channel,
 * 3 caught panic/poisoned lock, 4 allocation, 5 stale/wrong-kind handle,
 * 6 truncated service stream, 7 truncated USB envelope, 8 pending limit,
 * 9 identity/generation exhaustion. Panic poisons that state.
 */
#define SRL_WIRE_MAX_INPUT 1048576u
#define SRL_WIRE_FRAME_OUTPUT 3145728u
#define SRL_WIRE_BROKER_OUTPUT 98332u
/* kind 1 inner service, 2 total-length USB, 3 excludes-prefix USB,
 * 4 platform USB (option channel 0..11), 5 broker (option pending limit 1..4096),
 * 6 USB startup state (see sranipal_usb.h).
 * option must be zero for kinds 1..3 and 6. handle is writable aligned uint64_t.
 */
int32_t srl_wire_create(uint32_t kind, uint32_t option, uint64_t *handle);
int32_t srl_wire_close(uint64_t handle);
/* Common buffer contract: input readable/initialized, output writable for its
 * capacity, output_len a separate aligned size_t disjoint from input/output.
 * No concurrent buffer mutation. Input/output may alias: input reads finish
 * before output writes. Failure leaves output/output_len untouched.
 * Framing failure resets partial input; invalid buffer arguments do not consume
 * input. Finish reports truncation without discarding state. Input <=1MiB.
 * Framer/transform capacity must be >=3MiB, even for empty operations.
 * Feed output: LE u32 packet count, then for each packet:
 * [u32 direction, u32 kind, u32 id, u32 channel, u32 opcode, u32 status,
 *  u32 payload_length, payload bytes]. All numbers LE; no payload zero-prefix.
 * Platform direction is the mask of the envelope completing the message.
 * action 1 feed, 2 reset, 3 finish, 4 buffered byte count (LE u64).
 * Non-feed input_len must be zero; zero-length input may be NULL.
 */
int32_t srl_wire_framer(uint64_t handle, uint32_t action, const uint8_t *input,
                       size_t input_len, uint8_t *output, size_t capacity, size_t *output_len);
/* operation 1 decode inner to packet batch; 2 platform OUT split (option
 * channel), output LE u32 count then [u32 length, fragment bytes] per fragment;
 * 3/4 wrap total/excludes-prefix USB (option direction); 5 encode inner from
 * five LE u32 header words, LE u32 payload length, payload. Option is ignored
 * for operations 1 and 5. Other pointer/capacity rules are as above.
 */
int32_t srl_wire_transform(uint32_t operation, uint32_t option, const uint8_t *input,
                          size_t input_len, uint8_t *output, size_t capacity, size_t *output_len);
/* Broker action 1 next ID without reserving; 2 commit validated request;
 * 3 accept; 4 expire; 5 cancel; 6 disconnect; 7 info; 8 read matching request.
 * now/timeout are finite seconds; commit requires positive timeout and finite
 * resulting deadline. Capacity >=98332. Unused scalar args are ignored.
 * Output LE [u64 generation,u64 next_id,u32 pending,u32 disposition,u32 count],
 * followed by count [u32 id,u32 opcode,u64 generation,f64 deadline] records.
 * Accept disposition 0 accepted, 1 unrelated, 2 expired (expired reply consumed).
 * Other actions use disposition 0. Records are in request insertion order.
 * Disconnect/cancel/expiry are host bookkeeping; no device command is sent.
 */
int32_t srl_wire_broker(uint64_t handle, uint32_t action, uint32_t identity,
                       uint32_t opcode, double now, double timeout,
                       uint8_t *output, size_t capacity, size_t *output_len);
#ifdef __cplusplus
}
#endif
#endif
