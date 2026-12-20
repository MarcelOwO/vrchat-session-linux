/* Standard public lip ABI fixture. No device or SDK dependency. */
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include "../../native/sranipal_linux.h"

static int calls;
static void block_at(const char *point) {
    const char *configured = getenv("LIP_TEST_STALL");
    if (configured && !strcmp(configured, point)) sleep(8);
}
int32_t Initial(int32_t type, void *config) {
    (void)config;
    block_at("initial");
    return type == 1 || type == 3 ? 0 : -1;
}
int32_t Release(int32_t type) {
    (void)type;
    block_at("release");
    return 0;
}
static void output(int32_t *seq, int32_t *stamp, void *image, float *weights, size_t count) {
    ++calls;
    *seq = calls;
    *stamp = calls * 17;
    memset(image, calls, 320000);
    for (size_t i = 0; i < count; ++i) weights[i] = (float)i / 128.f;
    if (calls == 2) block_at("getter");
}
int32_t GetLipData(SRLipData *data) {
    output(&data->frame, &data->time, data->image, data->weights, 27);
    return 0;
}
int32_t GetLipData_v2(SRLipDataV2 *data) {
    output(&data->frame, &data->time, data->image, data->weights, 60);
    return 0;
}
