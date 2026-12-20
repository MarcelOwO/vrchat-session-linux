#ifndef SRANIPAL_STARTUP_METADATA_H
#define SRANIPAL_STARTUP_METADATA_H
#include <stddef.h>
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif

struct srl_startup_metadata_reply {
    size_t written;
    uint32_t next_opcode; /* 0 at end of sequence */
};

/* Read-only platform metadata after normal access approval. Caller owns service
 * request IDs and checks response type, opcode, status and deadline. The first
 * query is 1420. discover is 0 or 1. Optional expected serial is 1..4096 ASCII
 * bytes or NULL/0. No pointers are retained. Close is idempotent. */
int32_t srl_startup_metadata_create(uint32_t version, const uint8_t *serial,
    size_t length, uint32_t discover, uint64_t *handle);
int32_t srl_startup_metadata_close(uint64_t handle);

/* Payload is at most 1 MiB minus 26 bytes. Input and output may overlap.
 * reply must be aligned and disjoint from output. Callers own all buffers and
 * exclude concurrent mutation. Calls on the same handle are serialized.
 *
 * 0: UTF-8 JSON update (unit or property object, state object, or catalogue
 * array). 10: terminal identity failure, UTF-8 detail. 11: malformed wire
 * reply, UTF-8 detail. 12: unsupported version with observed unit JSON object.
 * 13: unexpected opcode, UTF-8 detail, session unchanged.
 * 2: capacity too small; written is the size needed and session is unchanged.
 * 1: invalid argument, 3: internal error, 4: closed/unknown handle. These
 * statuses preserve the result buffers. No trailing NUL is included. */
int32_t srl_startup_metadata_accept(uint64_t handle, uint32_t opcode,
    const uint8_t *input, size_t length, uint8_t *output, size_t capacity,
    struct srl_startup_metadata_reply *reply);

#ifdef __cplusplus
}
#endif
#endif
