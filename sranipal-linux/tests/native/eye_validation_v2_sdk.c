/* An offline x64 ABI fixture for recorder process/CLI tests. */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include "../../native/sranipal_linux.h"

typedef struct { int16_t reserved, field; int32_t padding; size_t length; void *buffer; } Descriptor;
_Static_assert(sizeof(Descriptor) == 24, "Unexpected descriptor size");

static void fixation_fault(const char *operation) {
    const char *fault = getenv("EYE_FIXATION_FAULT");
    if (fault && !strcmp(fault, operation)) sleep(60);
}
int Initial(int selector, void *config) {
    fixation_fault("Initial");
    if (getenv("EYE_VALIDATION_FIXTURE_BLOCK")) sleep(60);
    return (selector == 2 && config == NULL) ? 0 : 1;
}
int Release(int selector) {
    fixation_fault("Release");
    return selector == 2 ? 0 : 1;
}
int32_t GetEyeData_v2(SREyeDataV2 *data) {
    static int sequence;
    const char *fault = getenv("EYE_FIXATION_FAULT");
    if (fault && !strcmp(fault, "crash")) _exit(33);
    if (sequence == 2) fixation_fault("third_read");
    fixation_fault("GetEyeData_v2");
    memset(data, 0, sizeof *data);
    data->frame_sequence = ++sequence;
    data->timestamp = sequence * 8;
    return 0;
}
int ViveSR_CreateModule(int kind, int *handle) {
    *handle = kind + 30;
    return (kind == 11 || kind == 14) ? 0 : 1;
}
int ViveSR_GetMultiDataSize(int handle, Descriptor *fields, int count) {
    const int bytes[2][4] = {{20000, 4, 4, 200}, {120, 20000, 4, 4}};
    if (count != 4 || (handle != 41 && handle != 44)) return 1;
    for (int i=0; i<count; ++i) {
        if (fields[i].field != i) return 1;
        fields[i].length = bytes[handle == 44][i];
    }
    return 0;
}
int ViveSR_GetMultiData(int handle, Descriptor *fields, int count) {
    const int expected[2][6] = {{1, 2, 0, 3, 1, 2}, {2, 3, 0, 1, 2, 3}};
    int prediction = handle == 44;
    if (count != 6 || (!prediction && handle != 41)) return 1;
    for (int i=0; i<count; ++i) {
        if (fields[i].field != expected[prediction][i]) return 1;
        unsigned char *p = fields[i].buffer;
        memset(p, 0, fields[i].length);
        if (i == 0 || i == 4) {
            int32_t seq = i == 4 && getenv("EYE_VALIDATION_FIXTURE_TORN") ? 2 : 1;
            memcpy(p, &seq, 4);
        } else if (i == 1 || i == 5) {
            int32_t timestamp = 123;
            memcpy(p, &timestamp, 4);
        } else if ((!prediction && i == 2) || (prediction && i == 3)) {
            memset(p, 0x63, fields[i].length);
        } else if (prediction) {
            for (int j=0; j<30; ++j) {
                float value = (float)j / 30.f;
                memcpy(p + 4*j, &value, 4);
            }
        } else {
            p[0] = 1;
        }
    }
    return 0;
}
