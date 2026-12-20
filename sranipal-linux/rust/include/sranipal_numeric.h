#ifndef SRANIPAL_NUMERIC_H
#define SRANIPAL_NUMERIC_H
#include <stddef.h>
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif
/* Migration ABI, separate from the public SRanipal SDK.
 * Versions: 1 legacy, 2 modern. State is exactly 0x310 bytes, raw is 30 floats.
 * Output storage is 28 floats for v1 (only 27 are public) or 60 for v2.
 * Buffers must remain valid during a call, f32 pointers must be aligned,
 * and writable state/output regions must not overlap. No pointers are retained.
 * Status: 0 success; 1 invalid argument; 2 invalid raw; 3 caught panic.
 */
uint32_t srl_numeric_abi_version(void);
int32_t srl_lip_initialize(uint32_t version, uint8_t *state, size_t state_len);
int32_t srl_lip_step(uint32_t version, uint8_t *state, size_t state_len,
                     const float *raw, size_t raw_len, float *output, size_t output_len);
/* Eye state is 0x360 initialized bytes. Initialize preserves untouched source
 * fields/padding; zero the buffer first for a fresh state. Raw is five floats.
 * Output is six floats for v1 or 30 for v2. Validity flags must be 0 or 1.
 * The same buffer lifetime, alignment, overlap and status rules apply.
 */
int32_t srl_eye_initialize(uint8_t *state, size_t state_len);
int32_t srl_eye_step(uint32_t version, uint8_t *state, size_t state_len,
                     const float *raw, size_t raw_len,
                     uint8_t left_origin_valid, uint8_t right_origin_valid,
                     float *output, size_t output_len);
/* Project 30 v2 expression values onto an associated 240-byte EyeData_v2
 * record. The two frame buffers may be unaligned. processed_count counts
 * aligned float elements. Output may overlap either input and needs no initial
 * contents. Buffers remain valid for the call and are never retained.
 * Status 1 rejects argument shape, pointer alignment, or flags outside 0/1.
 * Status 2 rejects frame fields, metadata, validity mismatch, or nonfinite
 * expressions. Status 3 signals a caught panic. Only success writes output.
 */
int32_t srl_eye_project_expressions(const uint8_t *measured, size_t measured_len,
                                    int32_t sequence, int32_t timestamp,
                                    uint8_t left_origin_valid, uint8_t right_origin_valid,
                                    const float *processed, size_t processed_count,
                                    uint8_t *output, size_t output_len);
/* Gaze migration state: 1592 bytes (enabled byte, seven reserved bytes,
 * eighteen original 88-byte scalar filter states). Fresh bank starts bypassed.
 * Input/output are 200-byte SDK Verbose records. Byte buffers need no alignment.
 * Writable state/output regions must not overlap. Status 2 means rejected
 * sensitivity or measurement/time; the other status and lifetime rules apply.
 * The caller owns the shared sensitivity getter and updates it after success.
 */
int32_t srl_gaze_initialize(uint8_t *state, size_t state_len, double sensitivity);
int32_t srl_gaze_set_sensitivity(uint8_t *state, size_t state_len, double sensitivity);
int32_t srl_gaze_apply(uint8_t *state, size_t state_len,
                      const uint8_t *input, size_t input_len, double timestamp,
                      uint8_t *output, size_t output_len);
/* Tracking conversions; lengths below are exact bytes, input -> output:
 * 1 engine eye 72->72, 2 engine wearable 252->248, 3 HTC callback 248->260,
 * 4 SDK single eye 72->48, 5 SDK Verbose 252->200,
 * 6 service -> concatenated HTC callback and SDK Verbose 252->460,
 * 7 service -> HTC header 16->24.
 * Output is initialized readable/writable storage; unwritten bytes survive.
 * Kind 6 uses a zeroed intermediate engine buffer. Offset applies to 3,6,7.
 * Input/output can alias and need no alignment. No concurrent access/retention.
 * Status: 0 success, 1 pointer/length/kind, 2 improvement count, 3 panic.
 * Rejected calls leave all caller bytes untouched.
 */
int32_t srl_tracking_convert(uint32_t kind, const uint8_t *input, size_t input_len,
                             int64_t clock_offset, uint8_t *output, size_t output_len);
uint64_t srl_clock_adjust(uint64_t timestamp, int64_t offset);
uint32_t srl_clock_timestamp_ms(uint64_t timestamp);
/* Encoded result packs low20 in bits 0..31, high20 in bits 32..63. */
uint64_t srl_clock_encode(int64_t value);
/* Invalid (>20-bit) input returns UINT64_MAX. */
uint64_t srl_clock_decode(uint32_t low, uint32_t high);
uint64_t srl_linux_sdk_clock(uint64_t nanoseconds);
/* CPU inference operators. Dimension order:
 * 1 conv: [N,C,H,W,O,KH,KW], input NCHW and weight OIHW; no padding, stride 1.
 * 2 pool: [N,C,H,W], even spatial dimensions, max 2x2, stride 2.
 * 3 dense: [rows,input_features,output_features], weight [outputs,features].
 * relu must be 0 or 1; pooling requires 0. All lengths count float elements.
 * Shapes, buffers and workspace are bounded to 32M elements and 2^31 products.
 * Inputs must be initialized, readable and aligned; output writable/aligned.
 * Empty pool weight/bias may be NULL. Input/output aliasing is supported.
 * No concurrent mutation or pointer retention. Output commits only on success.
 * Status: 0 success; 1 arguments/bounds; 2 nonfinite; 3 panic; 4 allocation.
 */
int32_t srl_inference_operator(uint32_t kind, const uint32_t *dimensions, size_t dimension_count,
                               uint32_t relu, const float *input, size_t input_len,
                               const float *weight, size_t weight_len, const float *bias, size_t bias_len,
                               float *output, size_t output_len);
/* Layout 1 eye: 100x200 bytes; 2 lip: 400x800 bytes. Output is 20000 floats.
 * Packed median5, split, cubic resize, uint8 saturation, float32 normalization.
 * The same status, pointer and transactional output rules apply.
 */
int32_t srl_inference_preprocess(uint32_t layout, const uint8_t *input, size_t input_len,
                                 float *output, size_t output_len);
/* Owned immutable shipped models: kind 1 eye, 2 lip. Integer handles are never
 * reused. Inputs borrowed only during each call; no caller pointers retained.
 * Same handle calls serialize; close rejects future lookups while a call already
 * holding the model may finish. All output buffers commit only on success.
 * Status: 0 success, 1 args/bounds, 2 nonfinite, 3 panic/poisoned lock,
 * 4 allocation/handle exhaustion, 5 stale handle, 6 identity, 7 file format.
 * create verifies BOTH exact graph and weight SHA256 identities in Rust.
 * Graph <=1MiB; parameters <=512MiB. handle is aligned writable u64.
 * Input/output may overlap, but must not be concurrently modified.
 */
int32_t srl_model_create(uint32_t kind, const uint8_t *graph, size_t graph_len,
                         const uint8_t *params, size_t params_len, uint64_t *handle);
int32_t srl_model_close(uint64_t handle);
/* info: exactly eight aligned u64 fields: kind, input elements, output elements,
 * parameter tensors, parameter elements, owned working f32 elements,
 * image scratch bytes, successful run count. Excludes transient GEMM scratch.
 */
int32_t srl_model_info(uint64_t handle, uint64_t *output, size_t len);
/* Prepared finite f32 input: exactly 20000 elements. Output: 5 eye or 30 lip.
 * Both buffers aligned for float. Invalid/numerical errors allow a later retry.
 */
int32_t srl_model_run(uint64_t handle, const float *input, size_t len,
                      float *output, size_t out_len);
/* Packed eye 100x200 or lip 400x800 grayscale bytes; same output as run. */
int32_t srl_model_image(uint64_t handle, const uint8_t *input, size_t len,
                        float *output, size_t out_len);
#ifdef __cplusplus
}
#endif
#endif
