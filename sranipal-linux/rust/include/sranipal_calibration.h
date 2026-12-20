#ifndef SRANIPAL_CALIBRATION_H
#define SRANIPAL_CALIBRATION_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Host transaction state only. No device I/O. Handles can be used from any
 * thread; each individual call is serialized with close. Opaque IDs are never
 * reused. The caller serializes multi-call transactions on a shared handle.
 *
 * Return codes: 0 success, 1 invalid argument, 2 insufficient capacity,
 * 3 internal failure, 4 closed handle, 5 exhausted resources; 10 invalid
 * time/command, 11 unavailable operation, 12 no pending request, 13 stale or
 * unrelated reply, 14 expired, 15 malformed reply, 16 malformed profile read,
 * 17 previously failed profile read, 18 no matching reply, 19 reconcile while
 * pending. For errors 10..19, retrieve the detail on the same thread before
 * the next calibration call.
 *
 * Input bytes are borrowed for one call. Supply valid, separate regions with
 * the stated sizes and alignment. Null byte buffers are allowed at length 0.
 * For read calls, a short buffer sets the required length and returns 2.
 * These reads never consume a result. */
enum srl_calibration_state {
    SRL_CAL_IDLE, SRL_CAL_ACTIVE, SRL_CAL_WAITING, SRL_CAL_UNCERTAIN, SRL_CAL_DISCONNECTED
};
enum srl_calibration_operation {
    SRL_CAL_START = 1, SRL_CAL_STOP, SRL_CAL_COLLECT, SRL_CAL_DISCARD, SRL_CAL_COMPUTE,
    SRL_CAL_RETRIEVE, SRL_CAL_RETRIEVE_CHANGED_PROFILE, SRL_CAL_APPLY, SRL_CAL_CLEAR,
    SRL_CAL_SET_LENS_CONFIGURATION
};
enum srl_calibration_result {
    SRL_CAL_ACK, SRL_CAL_PER_EYE, SRL_CAL_BLOB, SRL_CAL_DEVICE_ERROR
};
struct srl_calibration_snapshot {
    uint64_t generation;
    double deadline;
    uint32_t state, next_id, has_last_reply;
    uint32_t operation, previous_state, message_id, opcode; /* operation 0 if no pending request */
};
struct srl_calibration_outcome {
    uint32_t kind, value; /* per-eye uint32 or original nonzero device status */
};
struct srl_calibration_reply {
    size_t length;
    uint32_t completed, status;
};

int32_t srl_calibration_create(double timeout, uint64_t *id);
int32_t srl_calibration_close(uint64_t id);
int32_t srl_calibration_snapshot(uint64_t id, struct srl_calibration_snapshot *out);
int32_t srl_calibration_candidate(uint64_t id, uint32_t operation, uint32_t *next_id);
/* Pass the already encoded and validated command payload. Automatic IDs must
 * still match the current candidate when the request is committed. */
int32_t srl_calibration_begin(uint64_t id, uint32_t operation, uint32_t opcode,
                              uint32_t message_id, uint32_t automatic,
                              const uint8_t *payload, size_t length, double now);
int32_t srl_calibration_accept(uint64_t id, uint32_t message_id, uint32_t opcode,
                               uint32_t status, const uint8_t *payload, size_t length,
                               double now, struct srl_calibration_outcome *out);
/* Copy the last decoded profile. An empty profile is a valid result. */
int32_t srl_calibration_result_blob(uint64_t id, uint8_t *data, size_t cap, size_t *length);
/* Return completed=0 only while this exact request remains pending. A completed
 * reply retains its raw payload and original device status, including errors. */
int32_t srl_calibration_reply_for(uint64_t id, uint32_t message_id, uint32_t opcode,
                                  uint8_t *data, size_t cap, struct srl_calibration_reply *reply);
struct srl_calibration_read_failure {
    size_t length;
    uint32_t message_id, opcode;
};
/* Return opcode 0 when there is no failed profile read, or the original UTF-8
 * error detail and correlated request identity. */
int32_t srl_calibration_failed_read(uint64_t id, uint8_t *data, size_t cap,
                                    struct srl_calibration_read_failure *failure);
int32_t srl_calibration_expire(uint64_t id, double now, uint32_t *expired);
int32_t srl_calibration_transport_failed(uint64_t id, const uint8_t *detail, size_t length);
int32_t srl_calibration_disconnect(uint64_t id);
int32_t srl_calibration_reconcile(uint64_t id, uint32_t active);
/* UTF-8 without NUL termination. Size queries preserve the detail. */
int32_t srl_calibration_last_error(uint8_t *data, size_t cap, size_t *length);


/* Stateless mappings for source-checked calibration responses. Stream Engine
 * errors are uint32 bit patterns; HTC errors are signed (e.g. -2). */
int32_t srl_calibration_htc_from_stream_error(uint32_t stream_error);
int32_t srl_calibration_htc_from_stop_restore(uint32_t wire_status);
struct srl_calibration_mapped_status {
    uint32_t has_result, stream_error;
    int32_t htc_error;
};
/* Return 0 with has_result=0 for a successful stop awaiting restore. An
 * unsupported opcode or invalid output pointer returns 1 without modifying
 * output. Capture transport success/failure separately from these mappings. */
int32_t srl_calibration_response_status(uint32_t opcode, uint32_t wire_status,
                                        struct srl_calibration_mapped_status *out);

#ifdef __cplusplus
}
#endif
#endif
