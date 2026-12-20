#ifndef SRANIPAL_CALIBRATION_PROFILE_H
#define SRANIPAL_CALIBRATION_PROFILE_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Byte spans are length-delimited. Paths are native Linux bytes and serials
 * are UTF-8. A NULL optional span with zero length denotes absence.
 * All supplied spans and writable outputs must be valid through the call;
 * output regions must be correctly aligned and disjoint from other arguments. */
struct srl_profile_bytes { const uint8_t *data; size_t len; };
struct srl_profile_record {
    struct srl_profile_bytes identity, blob, metadata;
    uint32_t has_id, profile_id;
};
struct srl_profile_error { int32_t os_errno; uint8_t text[256]; };
/* Load visits exactly once on success. All record fields are borrowed only
 * within the synchronous callback. Return zero to accept the snapshot. */
typedef int32_t (*srl_profile_visitor)(const struct srl_profile_record *, void *);

enum srl_profile_kind { SRL_PROFILE_ARCHIVE_FILE = 1, SRL_PROFILE_WINDOWS_FILE = 2,
                        SRL_PROFILE_WINDOWS_BYTES = 3 };
enum srl_profile_startup_action { SRL_PROFILE_UNCHANGED, SRL_PROFILE_APPLY, SRL_PROFILE_START_STOP };
/* Return codes for load/save/stop: 0 success, 1 invalid argument, 2 invalid
 * profile/policy (UTF-8 detail), 3 OS error (errno), 4 rejected visitor, 5 panic.
 * Supply an error output for every call. Boolean and presence flags are 0/1. */
uint32_t srl_profile_abi_version(void);
int32_t srl_profile_load(uint32_t kind, struct srl_profile_bytes source,
                         struct srl_profile_bytes identity, uint32_t require_bound,
                         srl_profile_visitor visitor, void *context, struct srl_profile_error *detail);
int32_t srl_profile_save(struct srl_profile_bytes path, struct srl_profile_bytes identity,
                         struct srl_profile_bytes blob, uint32_t has_id, uint32_t profile_id,
                         uint32_t replace, struct srl_profile_error *detail);
uint32_t srl_profile_startup(uint32_t device_id, uint32_t local_id);
int32_t srl_profile_stop(uint32_t has_device_id, uint32_t device_id, uint32_t local_id,
                         struct srl_profile_bytes archive_identity, uint32_t has_archive_id,
                         uint32_t archive_id, struct srl_profile_bytes actual_identity,
                         uint32_t *apply, struct srl_profile_error *detail);

#ifdef __cplusplus
}
#endif
#endif
