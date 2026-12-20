#ifndef SRANIPAL_EYE_CLOCK_H
#define SRANIPAL_EYE_CLOCK_H
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif

/* Additive numeric ABI 1. Stateless eye-service clock policy. The caller owns
 * the schedule and supplies monotonic seconds, estimator data and request ids.
 * No clock reads, device transfers, allocation or retained pointers. */
typedef struct {
    double next_sync;
    uint64_t pending_token;       /* zero when there is no pending request */
    uint32_t pending_attempts;    /* zero when pending_token == 0 */
    uint32_t has_next_sync;       /* 0 or 1, zero on a new schedule */
} SrlEyeClockSchedule;

typedef struct {
    SrlEyeClockSchedule schedule;
    uint64_t completion_token;    /* zero unless finish completed a request */
    int32_t completion_status;    /* 0, -1 (exhausted) or 13 (unavailable) */
    uint32_t due;                 /* begin selected a clock exchange */
} SrlEyeClockDecision;

/* begin/finish return 0 on success, 1 on invalid input. Input and output must
 * cover aligned structures, and may overlap. Errors leave the output intact.
 * Boolean arguments must be 0 or 1. Times are seconds unless marked _us.
 * begin: new_token == 0 means no new request. waiting applies to the newly
 * received token or, if absent, the previous pending token.
 * finish: outcome 0=accepted, 1=completed slow sample, 2=no sample,
 * 3=transfer not submitted. attempt_limit is in [1,999]. */
int32_t srl_eye_clock_begin(const SrlEyeClockSchedule *schedule, double now,
                            uint64_t new_token, uint32_t waiting,
                            SrlEyeClockDecision *out);
int32_t srl_eye_clock_finish(const SrlEyeClockSchedule *schedule, uint32_t outcome,
                             double now, double interval, uint32_t attempt_limit,
                             SrlEyeClockDecision *out);

/* Scalar functions return their decision directly, or -1 on invalid input.
 * gate: 0=allow, 1=no offset, 2=stale/missing selected sample.
 * pump: 0=wait, 1=try synchronization, 2=poll the streaming transport. */
int32_t srl_eye_clock_gate(uint32_t has_offset, uint32_t has_selected,
                           uint64_t selected_after_us, uint64_t now_us,
                           uint32_t has_max_age, double max_age);
int32_t srl_eye_clock_pump(uint32_t streaming, uint32_t poll_due,
                           double now, double deadline);
#ifdef __cplusplus
}
#endif
#endif
