/* Private OpenVR driver for the SDK-to-agreement subprocess test. The official
 * Linux header, rather than the Python slot numbers, defines the ABI here. */
#include <openvr/openvr_capi.h>
#include <assert.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

enum { PROMPT = 123, BACKGROUND = 456 };
static FILE *events;
static bool active[BACKGROUND + 1], shown[BACKGROUND + 1], placed;
static bool mouse_up, pause_after_click;
static float mouse_x, mouse_y;

static void record(const char *line) {
    FILE *log = fopen(getenv("AGREEMENT_TEST_LOG"), "a");
    assert(log);
    fprintf(log, "%s\n", line);
    fclose(log);
}

intptr_t VR_InitInternal(EVRInitError *error, EVRApplicationType type) {
    assert(type == EVRApplicationType_VRApplication_Overlay);
    events = fopen(getenv("AGREEMENT_TEST_CLICKS"), "r");
    assert(events);
    record("initialize");
    *error = 0;
    return 1;
}

void VR_ShutdownInternal(void) {
    assert(!active[PROMPT] && !active[BACKGROUND]);
    record("shutdown");
    fclose(events);
}

static EVROverlayError create(char *key, char *name, VROverlayHandle_t *out) {
    assert(name && *name);
    if (!strcmp(key, "vive.pro.eye.eula.prompt")) *out = PROMPT;
    else if (!strcmp(key, "vive.pro.eye.eula.background")) *out = BACKGROUND;
    else return EVROverlayError_VROverlayError_UnknownOverlay;
    assert(!active[*out]);
    active[*out] = true;
    record(key);
    return 0;
}

static EVROverlayError destroy(VROverlayHandle_t h) {
    assert((h == PROMPT || h == BACKGROUND) && active[h]);
    active[h] = false;
    record(h == PROMPT ? "destroy prompt" : "destroy background");
    return 0;
}

static EVROverlayError width(VROverlayHandle_t h, float value) {
    assert((h == PROMPT && value == .8f) || (h == BACKGROUND && value == 30.f));
    return 0;
}

static EVROverlayError flag(VROverlayHandle_t h, VROverlayFlags f, bool on) {
    assert(on && (h == PROMPT || h == BACKGROUND));
    assert(f == VROverlayFlags_VisibleInDashboard ||
           (h == PROMPT && f == VROverlayFlags_MakeOverlaysInteractiveIfVisible));
    return 0;
}

static EVROverlayError alpha(VROverlayHandle_t h, float value) {
    assert(h == BACKGROUND && value == .75f);
    return 0;
}

static EVROverlayError relative(VROverlayHandle_t h, TrackedDeviceIndex_t device, HmdMatrix34_t *m) {
    assert(h == BACKGROUND && device == 0 && m->m[2][3] == -3.5f);
    return 0;
}

static ETrackingUniverseOrigin tracking_space(void) {
    return ETrackingUniverseOrigin_TrackingUniverseStanding;
}

static EVRCompositorError pose(TrackedDeviceIndex_t device, TrackedDevicePose_t *render, TrackedDevicePose_t *game) {
    assert(device == 0 && render && !game);
    memset(render, 0, sizeof *render);
    for (int i = 0; i < 3; i++) render->mDeviceToAbsoluteTracking.m[i][i] = 1;
    render->bPoseIsValid = render->bDeviceIsConnected = true;
    return 0;
}

static EVROverlayError absolute(VROverlayHandle_t h, ETrackingUniverseOrigin space, HmdMatrix34_t *m) {
    assert(h == PROMPT && space == tracking_space() && m->m[2][3] == -.8f);
    placed = true;
    return 0;
}

static EVROverlayError show(VROverlayHandle_t h) {
    assert(placed && (h == PROMPT || h == BACKGROUND) && active[h]);
    shown[h] = true;
    record(h == PROMPT ? "show prompt" : "show background");
    return 0;
}

static EVROverlayError raw(VROverlayHandle_t h, void *buffer, uint32_t w, uint32_t height, uint32_t channels) {
    const uint8_t *pixels = buffer;
    assert(buffer && channels == 4);
    if (h == BACKGROUND) {
        assert(w == 1 && height == 1 && !memcmp(buffer, "\0\0\0\377", 4));
    } else {
        assert(h == PROMPT && w == 720 && height == 486);
        /* Detect re-upload of the same unchecked UI after a checkbox event. */
        uint32_t hash = 2166136261u;
        for (size_t i = 0; i < (size_t)w * height * channels; ++i)
            hash = (hash ^ pixels[i]) * 16777619u;
        char line[32];
        snprintf(line, sizeof line, "texture %08x", hash);
        record(line);
    }
    return 0;
}

static EVROverlayError mouse_scale(VROverlayHandle_t h, HmdVector2_t *scale) {
    assert(h == PROMPT && scale->v[0] == 720 && scale->v[1] == 486);
    return 0;
}

static EVROverlayError input(VROverlayHandle_t h, VROverlayInputMethod method) {
    assert(h == PROMPT && method == VROverlayInputMethod_Mouse);
    return 0;
}

static bool overlay_event(VROverlayHandle_t h, struct VREvent_t *event, uint32_t size) {
    assert(h == PROMPT && size == sizeof *event);
    if (!shown[PROMPT] || !shown[BACKGROUND]) return false;
    if (pause_after_click) {
        pause_after_click = false;
        return false;  /* Give the production event loop a render tick. */
    }
    const char *gate = getenv("AGREEMENT_TEST_GATE");
    if (gate && access(gate, F_OK)) return false;
    if (!mouse_up && fscanf(events, "%f %f", &mouse_x, &mouse_y) != 2) {
        /* A mismapped button must end the test promptly when the script is exhausted. */
        memset(event, 0, size);
        event->eventType = EVREventType_VREvent_Quit;
        return true;
    }
    memset(event, 0, size);
    event->eventType = mouse_up ? EVREventType_VREvent_MouseButtonUp : EVREventType_VREvent_MouseButtonDown;
    event->data.mouse.x = mouse_x;
    event->data.mouse.y = 486 - mouse_y;
    event->data.mouse.button = EVRMouseButton_VRMouseButton_Left;
    pause_after_click = mouse_up;
    mouse_up = !mouse_up;
    return true;
}

static bool system_event(struct VREvent_t *event, uint32_t size) {
    assert(event && size == sizeof *event);
    return false;
}
static void acknowledge_quit(void) { record("acknowledge quit"); }
static void show_dashboard(char *key) {
    assert(!strcmp(key, "vive.pro.eye.calibration.dashboard"));
    record("show dashboard");
}

static struct VR_IVRSystem_FnTable system_table = {
    .PollNextEvent = system_event,
    .AcknowledgeQuit_Exiting = acknowledge_quit,
};
static struct VR_IVRCompositor_FnTable compositor_table = {
    .GetTrackingSpace = tracking_space,
    .GetLastPoseForTrackedDeviceIndex = pose,
};
static struct VR_IVROverlay_FnTable overlay_table = {
    .CreateOverlay = create, .DestroyOverlay = destroy,
    .SetOverlayAlpha = alpha, .SetOverlayFlag = flag, .SetOverlayWidthInMeters = width,
    .SetOverlayTransformAbsolute = absolute, .SetOverlayTransformTrackedDeviceRelative = relative,
    .ShowOverlay = show, .PollNextOverlayEvent = overlay_event, .SetOverlayRaw = raw,
    .SetOverlayMouseScale = mouse_scale, .SetOverlayInputMethod = input, .ShowDashboard = show_dashboard,
};

/* The client requests 028 even on hosts with 029 headers. The latter added
 * WaitLatchSync before PollNextOverlayEvent and GetOverlayLatchedTexture
 * before CreateDashboardOverlay. Drop them in descending order so that the
 * offsets still refer to the installed header, even on repeated requests. */
static intptr_t overlay_028(void) {
    if (!strcmp(IVROverlay_Version, "IVROverlay_028")) return (intptr_t)&overlay_table;
    assert(!strcmp(IVROverlay_Version, "IVROverlay_029"));
    static struct VR_IVROverlay_FnTable legacy;
    legacy = overlay_table;
    unsigned char *table = (unsigned char *)&legacy;
    const size_t dashboard = offsetof(struct VR_IVROverlay_FnTable, CreateDashboardOverlay);
    const size_t poll = offsetof(struct VR_IVROverlay_FnTable, PollNextOverlayEvent);
    assert(dashboard == 69 * sizeof(void *) && poll == 49 * sizeof(void *));
    memmove(table + dashboard - sizeof(void *), table + dashboard, sizeof legacy - dashboard);
    memmove(table + poll - sizeof(void *), table + poll, sizeof legacy - poll);
    return (intptr_t)&legacy;
}

intptr_t VR_GetGenericInterface(const char *name, EVRInitError *error) {
    *error = 0;
    if (!strcmp(name, "FnTable:IVRSystem_026")) return (intptr_t)&system_table;
    if (!strcmp(name, "FnTable:IVRCompositor_029")) return (intptr_t)&compositor_table;
    if (!strcmp(name, "FnTable:IVROverlay_028")) return overlay_028();
    *error = EVRInitError_VRInitError_Init_InterfaceNotFound;
    return 0;
}
