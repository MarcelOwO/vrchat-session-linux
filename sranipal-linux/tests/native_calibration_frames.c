/* Record the focus quad accepted at xrEndFrame on the same monotonic clock
 * as the simulated USB tracker. All graphics calls use native_openxr_mock.c. */
#define _POSIX_C_SOURCE 200809L
#include <assert.h>
#include <inttypes.h>
#include <openxr/openxr.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
#include <unistd.h>

XrResult __real_xrEndFrame(XrSession session, const XrFrameEndInfo *info);

XrResult __wrap_xrEndFrame(XrSession session, const XrFrameEndInfo *info) {
    static FILE *trace;
    static int64_t full_size_since;
    if (!trace) {
        trace = fopen(getenv("SRXR_TEST_FRAMES"), "w");
        assert(trace);
    }
    XrResult result = __real_xrEndFrame(session, info);
    if (result != XR_SUCCESS) return result;

    XrVector3f position = {0};
    float width = 0;
    for (uint32_t i = 0; i < info->layerCount; ++i) {
        const XrCompositionLayerQuad *quad = (const XrCompositionLayerQuad *)info->layers[i];
        XrExtent2Di pixels = quad->subImage.imageRect.extent;
        if (pixels.width == 64 && pixels.height == 64) {
            assert(quad->eyeVisibility == XR_EYE_VISIBILITY_BOTH && !width);
            assert(quad->size.width == quad->size.height);
            position = quad->pose.position;
            width = quad->size.width;
        }
    }
    struct timespec now;
    assert(clock_gettime(CLOCK_MONOTONIC, &now) == 0);
    int64_t ns = (int64_t)now.tv_sec * 1000000000 + now.tv_nsec;
    if (getenv("SRXR_TEST_STALL_HOLD") && position.x == 0 && width == .05f) {
        if (!full_size_since) full_size_since = ns;
        if (ns - full_size_since >= 200000000) {
            /* Stall while the presenter waits out its 500 ms hold. The helper
             * process still appears healthy. Reject this frame as soon as its
             * client needs graphics again, or fail if the client never asks. */
            struct pollfd input = {.fd = STDIN_FILENO, .events = POLLIN};
            assert(poll(&input, 1, 4000) == 1 && (input.revents & POLLIN));
            fprintf(trace, "%" PRId64 " stalled\n", ns);
            return XR_ERROR_RUNTIME_FAILURE;
        }
    } else {
        full_size_since = 0;
    }
    fprintf(trace, "%" PRId64 " %.9g %.9g %.9g %.9g\n",
            ns, position.x, position.y, position.z, width);
    return result;
}
