#ifndef SRANIPAL_MASTER_WIRE_H
#define SRANIPAL_MASTER_WIRE_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* ViveSR GetMultiData and GetMultiDataSize, excluding the transport envelope. */
typedef struct {
    uint16_t sequence, module_id, command, count;
    uint16_t fields[64];
} SrlSdkOutputRequest;

typedef struct {
    const uint8_t *data;
    uint64_t length;
} SrlSdkOutputField;

uint32_t srl_sdk_output_abi_version(void);

/* 0 success, 1 invalid argument/message, 2 short output, 3 internal failure.
 * Each pointer covers its declared range and each struct/size_t is aligned.
 * All buffers are caller-owned. Writable ranges must be disjoint from other
 * ranges. No pointers are retained. Unused output field IDs are zero. */
int32_t srl_sdk_output_parse(const uint8_t *packet, size_t len,
                             SrlSdkOutputRequest *out);

/* Nonzero SDK status requires NULL fields and count 0. For status 0, pass
 * one field per requested ID in order. Size replies (command 18) require
 * NULL field data and accept unsigned 64-bit lengths. Data replies (17)
 * use length-delimited bytes; an empty field may use NULL.
 *
 * out=NULL, cap=0 queries the size through needed. A short non-NULL output
 * returns 2 with needed set and leaves out untouched. Success writes only
 * the complete message and needed. Invalid inputs leave all outputs alone. */
int32_t srl_sdk_output_reply(const uint8_t *packet, size_t len, int32_t status,
                             const SrlSdkOutputField *fields, size_t count,
                             uint8_t *out, size_t cap, size_t *needed);

/* Header-only module create, lifecycle, and link requests (commands 10–16).
 * On create, module is the requested module type. For a link, module and
 * destination are the source and destination handles. All three signed
 * request words are preserved, even when unused by the command. */
typedef struct {
    uint32_t process_id;
    uint16_t sequence, command;
    int16_t module, destination, mode;
    uint16_t reserved; /* always zero */
} SrlSdkLifecycleRequest;

uint32_t srl_sdk_lifecycle_abi_version(void);
int32_t srl_sdk_lifecycle_parse(const uint8_t *packet, size_t len,
                                SrlSdkLifecycleRequest *out);

/* The status is the signed SDK result. A create reply always includes
 * created_module (also on failure); other commands ignore it. Buffer, size
 * query, alignment, non-overlap and return conventions match output_reply. */
int32_t srl_sdk_lifecycle_reply(const uint8_t *packet, size_t len,
                                int32_t status, int32_t created_module,
                                uint8_t *out, size_t cap, size_t *needed);

/* Operations decoded from context commands 1, 2 and module commands 19–21. */
enum SrlSdkControlOperation {
    SRL_SDK_REGISTER = 1,
    SRL_SDK_DESTROY_CONTEXT = 2,
    SRL_SDK_GET_BOOL = 3,
    SRL_SDK_SET_BOOL = 4,
    SRL_SDK_GET_DOUBLE = 5,
    SRL_SDK_SET_DOUBLE = 6,
    SRL_SDK_GET_CALIBRATION = 7,
    SRL_SDK_SET_CALIBRATION = 8,
    SRL_SDK_UNSUPPORTED_CALIBRATION = 9,
    SRL_SDK_GET_CLOCK = 10,
    SRL_SDK_MODULE_INFO = 11
};
typedef struct {
    double double_value;
    uint32_t process_id;
    int32_t handle;
    float point[3];
    uint16_t sequence, operation;
    int16_t module_id, parameter;
    uint8_t bool_value, point_count;
    uint16_t reserved;
} SrlSdkControlRequest;

typedef struct {
    double double_value;
    uint32_t low, high;
    int32_t handle;
    uint8_t bool_value;
    uint8_t module_info[20];
    uint8_t reserved[7];
} SrlSdkControlValue;

uint32_t srl_sdk_control_abi_version(void);
int32_t srl_sdk_control_parse(const uint8_t *packet, size_t len,
                              SrlSdkControlRequest *out);

/* Use a zero-initialized value with the field named by the getter, including
 * on a failing SDK status. Clock words are unsigned and ordered low, high.
 * Module info is a fixed 20-byte record. Setters and context calls accept
 * NULL for value. Unsupported calibration uses status 1 and an empty reply
 * value. Buffer and return conventions match output_reply. */
int32_t srl_sdk_control_reply(const uint8_t *packet, size_t len, int32_t status,
                              const SrlSdkControlValue *value,
                              uint8_t *out, size_t cap, size_t *needed);
#ifdef __cplusplus
}
#endif
#endif
