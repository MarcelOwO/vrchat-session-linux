/* Link-time test doubles. No OpenXR/EGL/GL libraries or devices are used. */
#define _POSIX_C_SOURCE 200809L
#define XR_USE_PLATFORM_EGL
#define XR_USE_GRAPHICS_API_OPENGL
#include <EGL/egl.h>
#include <EGL/eglext.h>
#include <GL/gl.h>
#include <openxr/openxr.h>
#include <openxr/openxr_platform.h>
#include <assert.h>
#include <signal.h>
#include <stdbool.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static unsigned frame_count, next_swapchain=10;
static int last_layers=-1;
static bool initialized, frame_started;
static void log_event(const char *format,...) {
    FILE *file=fopen(getenv("SRXR_TEST_LOG"),"a");assert(file);
    va_list args;va_start(args,format);vfprintf(file,format,args);va_end(args);
    fputc('\n',file);fclose(file);
}
static int mode(const char *value) {
    const char *setting=getenv("SRXR_TEST_CASE");return setting && !strcmp(setting,value);
}
/* State changes are driven by a temporary input file in the isolated tests.
 * Each frame observes a single generation for both hands. */
static bool has_actions;
static char path_names[32][XR_MAX_PATH_LENGTH];
static unsigned path_count;
static struct {
    unsigned generation;
    int focused;
    struct {int active,pressed;float x,y;} hands[2];
} pointer_state={.focused=1};

static void refresh_pointer(void) {
    char name[1024];
    snprintf(name,sizeof name,"%s.input",getenv("SRXR_TEST_LOG"));
    FILE *fp=fopen(name,"r");
    if (!fp) return;
    unsigned generation;int focused,active[2],pressed[2];float x[2],y[2];
    int fields=fscanf(fp,"%u %d %d %d %f %f %d %d %f %f",&generation,&focused,
        &active[0],&pressed[0],&x[0],&y[0],&active[1],&pressed[1],&x[1],&y[1]);
    fclose(fp);
    assert(fields==10);
    pointer_state.generation=generation;
    pointer_state.focused=focused;
    for (int i=0;i<2;i++) {
        pointer_state.hands[i].active=active[i];pointer_state.hands[i].pressed=pressed[i];
        pointer_state.hands[i].x=x[i];pointer_state.hands[i].y=y[i];
    }
}
XrResult xrStringToPath(XrInstance instance,const char *name,XrPath *path) {
    assert(instance && strlen(name)<XR_MAX_PATH_LENGTH);
    unsigned i=0;for (;i<path_count;i++) if (!strcmp(path_names[i],name)) break;
    if (i==path_count) {assert(path_count<32);strcpy(path_names[path_count++],name);}
    *path=i+1;return XR_SUCCESS;
}
XrResult xrCreateActionSet(XrInstance instance,const XrActionSetCreateInfo *info,XrActionSet *set) {
    assert(instance && !strcmp(info->actionSetName,"overlay_pointer"));
    *set=(XrActionSet)(uintptr_t)40;has_actions=true;log_event("create-action-set");return XR_SUCCESS;
}
XrResult xrCreateAction(XrActionSet set,const XrActionCreateInfo *info,XrAction *action) {
    assert(set && info->countSubactionPaths==2);
    assert(!strcmp(path_names[info->subactionPaths[0]-1],"/user/hand/left"));
    assert(!strcmp(path_names[info->subactionPaths[1]-1],"/user/hand/right"));
    *action=(XrAction)(uintptr_t)(info->actionType==XR_ACTION_TYPE_POSE_INPUT?41:42);
    return XR_SUCCESS;
}
XrResult xrSuggestInteractionProfileBindings(XrInstance instance,const XrInteractionProfileSuggestedBinding *info) {
    const char *profile=path_names[info->interactionProfile-1];
    assert(instance && info->countSuggestedBindings==4);
    for (unsigned i=0;i<2;i++) {
        char prefix[64],expected[XR_MAX_PATH_LENGTH];
        snprintf(prefix,sizeof prefix,"/user/hand/%s/input",i?"right":"left");
        snprintf(expected,sizeof expected,"%s/aim/pose",prefix);
        assert((uintptr_t)info->suggestedBindings[i*2].action==41);
        assert(!strcmp(expected,path_names[info->suggestedBindings[i*2].binding-1]));
        snprintf(expected,sizeof expected,"%s/%s/click",prefix,strstr(profile,"simple")?"select":"trigger");
        assert((uintptr_t)info->suggestedBindings[i*2+1].action==42);
        assert(!strcmp(expected,path_names[info->suggestedBindings[i*2+1].binding-1]));
    }
    log_event("suggest %s",profile);
    return mode("no-controller-profiles")?XR_ERROR_PATH_UNSUPPORTED:XR_SUCCESS;
}
XrResult xrAttachSessionActionSets(XrSession session,const XrSessionActionSetsAttachInfo *info) {
    assert(session && !initialized && info->countActionSets==1 && *info->actionSets);
    log_event("attach-actions");return XR_SUCCESS;
}
XrResult xrCreateActionSpace(XrSession session,const XrActionSpaceCreateInfo *info,XrSpace *space) {
    assert(session && (uintptr_t)info->action==41 && info->poseInActionSpace.orientation.w==1);
    *space=(XrSpace)(uintptr_t)(49+info->subactionPath);
    if (mode("right-space-failure") && info->subactionPath==2) {*space=XR_NULL_HANDLE;return XR_ERROR_RUNTIME_FAILURE;}
    return XR_SUCCESS;
}
XrResult xrSyncActions(XrSession session,const XrActionsSyncInfo *info) {
    assert(session && frame_started && info->countActiveActionSets==1);
    assert((uintptr_t)info->activeActionSets[0].actionSet==40);
    static unsigned last=UINT32_MAX;
    if (last!=pointer_state.generation) {
        last=pointer_state.generation;
        log_event("sync %u",last);
    }
    return XR_SUCCESS;
}
XrResult xrGetActionStateBoolean(XrSession session,const XrActionStateGetInfo *query,XrActionStateBoolean *state) {
    assert(session && (uintptr_t)query->action==42 && query->subactionPath>=1 && query->subactionPath<=2);
    unsigned i=(unsigned)query->subactionPath-1;
    state->isActive=pointer_state.hands[i].active;state->currentState=pointer_state.hands[i].pressed;
    return XR_SUCCESS;
}
XrResult xrGetActionStatePose(XrSession session,const XrActionStateGetInfo *query,XrActionStatePose *state) {
    assert(session && (uintptr_t)query->action==41 && query->subactionPath>=1 && query->subactionPath<=2);
    state->isActive=pointer_state.hands[query->subactionPath-1].active;return XR_SUCCESS;
}
XrResult xrLocateSpace(XrSpace space,XrSpace view,XrTime time,XrSpaceLocation *location) {
    assert((uintptr_t)space>=50 && (uintptr_t)space<=51 && (uintptr_t)view==3 && time>0);
    unsigned i=(unsigned)(uintptr_t)space-50;
    location->locationFlags=XR_SPACE_LOCATION_ORIENTATION_VALID_BIT|XR_SPACE_LOCATION_POSITION_VALID_BIT;
    location->pose.orientation.w=1;
    location->pose.position=(XrVector3f){pointer_state.hands[i].x,pointer_state.hands[i].y,0};
    return XR_SUCCESS;
}
XrResult xrDestroyActionSet(XrActionSet set) {
    assert((uintptr_t)set==40);log_event("destroy-action-set");return XR_SUCCESS;
}
XrResult xrEnumerateInstanceExtensionProperties(const char *layer,uint32_t capacity,uint32_t *count,XrExtensionProperties *properties) {
    assert(!layer);*count=mode("no-overlay")?1:2;
    if (!capacity) return XR_SUCCESS;
    assert(capacity>=*count);
    strcpy(properties[0].extensionName,XR_MNDX_EGL_ENABLE_EXTENSION_NAME);
    if (*count==2) strcpy(properties[1].extensionName,XR_EXTX_OVERLAY_EXTENSION_NAME);
    log_event("extensions %u",*count);return XR_SUCCESS;
}
XrResult xrCreateInstance(const XrInstanceCreateInfo *info,XrInstance *instance) {
    assert(info->enabledExtensionCount==2);
    assert(!strcmp(info->enabledExtensionNames[0],XR_EXTX_OVERLAY_EXTENSION_NAME));
    assert(!strcmp(info->enabledExtensionNames[1],XR_MNDX_EGL_ENABLE_EXTENSION_NAME));
    *instance=(XrInstance)(uintptr_t)1;log_event("create-instance");return XR_SUCCESS;
}
XrResult xrGetSystem(XrInstance instance,const XrSystemGetInfo *info,XrSystemId *system) {
    assert(instance && info->formFactor==XR_FORM_FACTOR_HEAD_MOUNTED_DISPLAY);*system=1;return XR_SUCCESS;
}
static XrResult graphics_requirements(XrInstance instance,XrSystemId system,XrGraphicsRequirementsOpenGLKHR *info) {
    assert(instance && system);info->minApiVersionSupported=XR_MAKE_VERSION(3,0,0);
    info->maxApiVersionSupported=XR_MAKE_VERSION(4,6,0);return XR_SUCCESS;
}
XrResult xrGetInstanceProcAddr(XrInstance instance,const char *name,PFN_xrVoidFunction *function) {
    assert(instance && !strcmp(name,"xrGetOpenGLGraphicsRequirementsKHR"));
    *function=(PFN_xrVoidFunction)graphics_requirements;return XR_SUCCESS;
}
EGLDisplay eglGetPlatformDisplay(EGLenum platform,void *display,const EGLAttrib *attributes) {
    assert(platform==EGL_PLATFORM_SURFACELESS_MESA && display==EGL_DEFAULT_DISPLAY && !attributes);
    log_event("surfaceless-egl");return (EGLDisplay)(uintptr_t)1;
}
EGLBoolean eglInitialize(EGLDisplay display,EGLint *major,EGLint *minor) {
    assert(display);*major=1;*minor=5;return EGL_TRUE;
}
EGLBoolean eglBindAPI(EGLenum api) {assert(api==EGL_OPENGL_API);return EGL_TRUE;}
EGLBoolean eglChooseConfig(EGLDisplay display,const EGLint *attributes,EGLConfig *config,EGLint size,EGLint *count) {
    assert(display && attributes && size==1);*config=(EGLConfig)(uintptr_t)1;*count=1;return EGL_TRUE;
}
EGLContext eglCreateContext(EGLDisplay display,EGLConfig config,EGLContext share,const EGLint *attributes) {
    assert(display && config && !share && attributes);return (EGLContext)(uintptr_t)1;
}
EGLSurface eglCreatePbufferSurface(EGLDisplay display,EGLConfig config,const EGLint *attributes) {
    assert(display && config && attributes[0]==EGL_WIDTH && attributes[1]==1 && attributes[3]==1);
    return (EGLSurface)(uintptr_t)1;
}
EGLBoolean eglMakeCurrent(EGLDisplay display,EGLSurface draw,EGLSurface read,EGLContext context) {
    (void)draw;(void)read;(void)context;assert(display);return EGL_TRUE;
}
__eglMustCastToProperFunctionPointerType eglGetProcAddress(const char *name) {(void)name;return NULL;}
XrResult xrCreateSession(XrInstance instance,const XrSessionCreateInfo *info,XrSession *session) {
    assert(instance && info->systemId && info->next);
    const XrGraphicsBindingEGLMNDX *binding=info->next;
    assert(binding->type==XR_TYPE_GRAPHICS_BINDING_EGL_MNDX && binding->display && binding->config && binding->context && binding->getProcAddress);
    const XrSessionCreateInfoOverlayEXTX *overlay=binding->next;
    assert(overlay && overlay->type==XR_TYPE_SESSION_CREATE_INFO_OVERLAY_EXTX && !overlay->createFlags);
    assert(overlay->sessionLayersPlacement>0 && !overlay->next);
    *session=(XrSession)(uintptr_t)2;log_event("overlay-session %u",overlay->sessionLayersPlacement);return XR_SUCCESS;
}
XrResult xrCreateReferenceSpace(XrSession session,const XrReferenceSpaceCreateInfo *info,XrSpace *space) {
    assert(session && info->referenceSpaceType==XR_REFERENCE_SPACE_TYPE_VIEW && info->poseInReferenceSpace.orientation.w==1);
    *space=(XrSpace)(uintptr_t)3;return XR_SUCCESS;
}
XrResult xrEnumerateSwapchainFormats(XrSession session,uint32_t capacity,uint32_t *count,int64_t *formats) {
    assert(session);*count=1;if (capacity) formats[0]=GL_RGBA8;return XR_SUCCESS;
}
XrResult xrPollEvent(XrInstance instance,XrEventDataBuffer *buffer) {
    assert(instance);
    XrSessionState next=XR_SESSION_STATE_READY;
    if (initialized) {
        if (!has_actions) return XR_EVENT_UNAVAILABLE;
        refresh_pointer();
        static int last=-1;
        if (last==pointer_state.focused) return XR_EVENT_UNAVAILABLE;
        last=pointer_state.focused;
        next=last?XR_SESSION_STATE_FOCUSED:XR_SESSION_STATE_VISIBLE;
        log_event("focus %d generation %u",last,pointer_state.generation);
    }
    initialized=true;
    XrEventDataSessionStateChanged state={.type=XR_TYPE_EVENT_DATA_SESSION_STATE_CHANGED,.session=(XrSession)(uintptr_t)2,.state=next};
    memcpy(buffer,&state,sizeof state);return XR_SUCCESS;
}
XrResult xrBeginSession(XrSession session,const XrSessionBeginInfo *info) {
    assert(session && info->primaryViewConfigurationType==XR_VIEW_CONFIGURATION_TYPE_PRIMARY_STEREO);return XR_SUCCESS;
}
XrResult xrEndSession(XrSession session) {assert(session);return XR_SUCCESS;}
XrResult xrWaitFrame(XrSession session,const XrFrameWaitInfo *info,XrFrameState *state) {
    assert(session && info && !frame_started);struct timespec delay={.tv_nsec=1000000};nanosleep(&delay,NULL);
    if (mode("session-loss-pending")) return XR_SESSION_LOSS_PENDING;
    state->predictedDisplayTime=1000000000+(++frame_count)*1000000;
    state->shouldRender=!(mode("never-rendering") || (mode("hidden-then-visible") && frame_count<3) || (mode("lost-rendering") && frame_count>=2));
    if (frame_count<=3) log_event("frame %u render=%u",frame_count,state->shouldRender);
    return XR_SUCCESS;
}
XrResult xrBeginFrame(XrSession session,const XrFrameBeginInfo *info) {
    assert(session && info && !frame_started);frame_started=true;return XR_SUCCESS;
}
XrResult xrLocateViews(XrSession session,const XrViewLocateInfo *info,XrViewState *state,uint32_t capacity,uint32_t *count,XrView *views) {
    assert(session && info->space==(XrSpace)(uintptr_t)3 && capacity==2);
    if (mode("locate-failure")) return XR_ERROR_SESSION_LOST;
    *count=2;state->viewStateFlags=mode("no-ipd")?0:XR_VIEW_STATE_POSITION_VALID_BIT;
    views[0].pose.position.x=-.032f;views[1].pose.position.x=.032f;return XR_SUCCESS;
}
XrResult xrEndFrame(XrSession session,const XrFrameEndInfo *info) {
    assert(session && frame_started && info->environmentBlendMode==XR_ENVIRONMENT_BLEND_MODE_OPAQUE);
    frame_started=false;
    if (last_layers!=(int)info->layerCount) {
        last_layers=(int)info->layerCount;log_event("layers %u",info->layerCount);
    }
    for (uint32_t i=0;i<info->layerCount;i++) {
        const XrCompositionLayerQuad *quad=(const XrCompositionLayerQuad *)info->layers[i];
        assert(quad->type==XR_TYPE_COMPOSITION_LAYER_QUAD && quad->space==(XrSpace)(uintptr_t)3);
        assert(quad->eyeVisibility==XR_EYE_VISIBILITY_BOTH && quad->pose.position.z<0 && quad->size.width>0 && quad->size.height>0);
        assert(quad->layerFlags==(XR_COMPOSITION_LAYER_BLEND_TEXTURE_SOURCE_ALPHA_BIT|XR_COMPOSITION_LAYER_UNPREMULTIPLIED_ALPHA_BIT));
    }
    if (mode("end-failure-on-show") && info->layerCount) return XR_ERROR_RUNTIME_FAILURE;
    if (mode("end-failure-on-second-target-frame") && info->layerCount) {
        static unsigned target_frames;
        if (++target_frames==2) return XR_ERROR_RUNTIME_FAILURE;
    }
    return XR_SUCCESS;
}
XrResult xrCreateSwapchain(XrSession session,const XrSwapchainCreateInfo *info,XrSwapchain *swapchain) {
    assert(session && info->format==GL_RGBA8 && info->sampleCount==1 && info->arraySize==1 && info->faceCount==1);
    *swapchain=(XrSwapchain)(uintptr_t)next_swapchain++;log_event("swapchain %u %u",info->width,info->height);return XR_SUCCESS;
}
XrResult xrEnumerateSwapchainImages(XrSwapchain swapchain,uint32_t capacity,uint32_t *count,XrSwapchainImageBaseHeader *images) {
    assert(swapchain);*count=2;
    if (capacity) {assert(capacity==2);XrSwapchainImageOpenGLKHR *p=(XrSwapchainImageOpenGLKHR *)images;
        for (unsigned i=0;i<2;i++) {assert(p[i].type==XR_TYPE_SWAPCHAIN_IMAGE_OPENGL_KHR);p[i].image=i+1;}}
    return XR_SUCCESS;
}
XrResult xrAcquireSwapchainImage(XrSwapchain swapchain,const XrSwapchainImageAcquireInfo *info,uint32_t *index) {
    assert(swapchain && info);*index=0;return mode("acquire-session-loss")?XR_SESSION_LOSS_PENDING:XR_SUCCESS;
}
XrResult xrWaitSwapchainImage(XrSwapchain swapchain,const XrSwapchainImageWaitInfo *info) {
    assert(swapchain && info->timeout==1000000000);log_event("wait-image");return mode("image-timeout")?XR_TIMEOUT_EXPIRED:XR_SUCCESS;
}
XrResult xrReleaseSwapchainImage(XrSwapchain swapchain,const XrSwapchainImageReleaseInfo *info) {
    assert(swapchain && info);log_event("release-image");return XR_SUCCESS;
}
void glBindTexture(GLenum target,GLuint texture) {assert(target==GL_TEXTURE_2D && texture);}
void glPixelStorei(GLenum pname,GLint param) {assert(pname==GL_UNPACK_ALIGNMENT && param==1);}
void glTexSubImage2D(GLenum target,GLint level,GLint x,GLint y,GLsizei width,GLsizei height,GLenum format,GLenum type,const void *pixels) {
    assert(target==GL_TEXTURE_2D && !level && !x && !y && format==GL_RGBA && type==GL_UNSIGNED_BYTE);
    const unsigned char *data=pixels;
    log_event("upload %d %d %u %u",width,height,data[0],data[(size_t)(height-1)*width*4]);
    if (mode("stop-on-texture-update") && data[0]==42) raise(SIGTERM);
}
GLenum glGetError(void) {return GL_NO_ERROR;}
void glFlush(void) {}
XrResult xrDestroySwapchain(XrSwapchain swapchain) {assert(swapchain);log_event("destroy-swapchain");return XR_SUCCESS;}
XrResult xrDestroySpace(XrSpace space) {assert(space);log_event("destroy-space");return XR_SUCCESS;}
XrResult xrDestroySession(XrSession session) {assert(session && !frame_started);log_event("destroy-session");return XR_SUCCESS;}
XrResult xrDestroyInstance(XrInstance instance) {assert(instance);log_event("destroy-instance");return XR_SUCCESS;}
EGLBoolean eglDestroySurface(EGLDisplay display,EGLSurface surface) {assert(display && surface);return EGL_TRUE;}
EGLBoolean eglDestroyContext(EGLDisplay display,EGLContext context) {assert(display && context);return EGL_TRUE;}
EGLBoolean eglTerminate(EGLDisplay display) {assert(display);log_event("destroy-egl");return EGL_TRUE;}
