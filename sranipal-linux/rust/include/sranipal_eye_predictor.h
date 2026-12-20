#ifndef SRANIPAL_EYE_PREDICTOR_H
#define SRANIPAL_EYE_PREDICTOR_H
#include <stdint.h>
#include <stddef.h>
#ifdef __cplusplus
extern "C" {
#endif

#define SRL_EYE_PREDICTOR_RESULT_BYTES 21468u
#define SRL_EYE_PREDICTOR_PAYLOAD_BYTES 20584u
#define SRL_EYE_PREDICTOR_BYPASS_V1 1u
#define SRL_EYE_PREDICTOR_BYPASS_V2 2u
#define SRL_EYE_PREDICTOR_REQUIRE_RAW 4u

/* ABI 1. Each handle owns a verified model, image cache, and v1/v2 history.
 * Calls on a handle serialize. A call that acquired it before close may
 * finish. A closed handle is never reused. No caller pointers are retained.
 * Status codes are 0 success, 1 argument/length, 2 rejected sample, 3 panic
 * or poison, 4 allocation/exhaustion, 5 closed/unknown handle, 6 model
 * identity mismatch, 7 malformed model. Failure leaves output untouched. */
uint32_t srl_eye_predictor_abi_version(void);
int32_t srl_eye_predictor_create(const uint8_t *graph, size_t graph_len,
    const uint8_t *params, size_t params_len, uint64_t *handle);
int32_t srl_eye_predictor_close(uint64_t handle);

/* Supply the 200-byte measured verbose SDK record and the 20000 packed stereo
 * pixels, or NULL with zero length for the initial zeroed camera buffer.
 * Sequence and timestamp are signed 32-bit SDK metadata. All input buffers
 * may overlap result. The caller must prevent concurrent writes to inputs
 * and concurrent access to outputs. Integer output pointers must be aligned.
 * On success, result contains exactly 21468 bytes in little-endian layout:
 *   0..240        projected EyeData_v2
 *   240..440      original measured verbose
 *   440..464      six v1 floats
 *   464..20464    packed 100 by 200 image
 *   20464..20584  thirty v2 floats
 *   20584..20604  five raw inference floats (all zero if both continuous
 *                 predictors bypass and REQUIRE_RAW is clear)
 *   20604..21468  same-frame v2 numerical state, including bypass retention
 */
int32_t srl_eye_predictor_process(uint64_t handle, const uint8_t *verbose,
    size_t verbose_len, int32_t sequence, int32_t timestamp_ms, const uint8_t *image,
    size_t image_len, uint32_t flags, uint8_t *result, size_t result_len);
/* Supply five raw floats to a hosted predictor that requests input after SDK
 * publication. Input accepts the same image forms as process. Neither SDK
 * predictor history advances. Raw must cover five aligned writable floats. */
int32_t srl_eye_predictor_infer(uint64_t handle, const uint8_t *image,
    size_t image_len, float *raw, size_t count);
/* Two counters: model evaluations and reuses of the previous raw prediction. */
int32_t srl_eye_predictor_stats(uint64_t handle, uint64_t *out, size_t len);

#ifdef __cplusplus
}
#endif
#endif
