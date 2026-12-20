/* A private OpenXR overlay process. It never creates a normal scene session.
 * stdin:  <u32 opcode,u32 handle,u32 length> + payload (little endian).
 * stdout: <i32 status,u32 length> + payload. Startup success is "SRXR1".
 * All runtime/GL ownership lives on this thread and ends with this process.
 */
#define _POSIX_C_SOURCE 200809L
#define XR_USE_PLATFORM_EGL
#define XR_USE_GRAPHICS_API_OPENGL
#include <EGL/egl.h>
#include <EGL/eglext.h>
#include <GL/gl.h>
#include <openxr/openxr.h>
#include <openxr/openxr_platform.h>
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#define MAX_PAYLOAD (4u * 1024u * 1024u)
#define MAX_HANDLES 4u
#define MAX_IMAGES 256u

struct overlay {
    uint32_t handle, width, height;
    float meters;
    XrVector3f position;
    bool visible, uploaded;
    XrSwapchain swapchain;
    XrSwapchainImageOpenGLKHR *images;
    uint32_t image_count;
};

struct pointer_record {
    uint32_t first, second;
    float x, y;
};

struct pointer_input {
    bool enabled, focused;
    XrActionSet set;
    XrAction aim, select;
    XrPath hand_paths[2];
    XrSpace spaces[2];
    uint32_t target;
    struct pointer_record hands[2]; /* active, pressed, x, y */
    bool captured[2]; /* A down was emitted over the quad. */
    struct pointer_record events[64]; /* kind, hand, x, y */
    unsigned count;
};

struct application {
    XrInstance instance;
    XrSystemId system;
    XrSession session;
    XrSpace view_space;
    struct pointer_input pointer;
    EGLDisplay display;
    EGLContext context;
    EGLSurface surface;
    EGLConfig config;
    bool running, ready, closing, frame_started, input_closed;
    XrTime frame_time;
    bool ipd_valid;
    float ipd;
    int64_t ipd_stamp;
    int64_t format;
    uint32_t next_handle;
    struct overlay overlays[MAX_HANDLES];
    unsigned char *input;
    size_t used;
    unsigned char replies[520];
    size_t reply_length;
    char error[512];
};

static volatile sig_atomic_t stopped;
static struct application *queue_replies;
static void stop_signal(int signal_number) { (void)signal_number; stopped = 1; }
static int64_t monotonic_ns(void) {
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now)) return 0;
    return (int64_t)now.tv_sec * 1000000000 + now.tv_nsec;
}
static uint32_t read_u32(const unsigned char *p) {
    return (uint32_t)p[0] | (uint32_t)p[1]<<8 | (uint32_t)p[2]<<16 | (uint32_t)p[3]<<24;
}
static void write_u32(unsigned char *p, uint32_t value) {
    for (unsigned i = 0; i < 4; ++i) p[i] = (unsigned char)(value >> (8*i));
}
static float read_float(const unsigned char *p) {
    uint32_t bits = read_u32(p); float value;
    memcpy(&value, &bits, sizeof value); return value;
}
static int failure(struct application *app, const char *message) {
    snprintf(app->error, sizeof app->error, "%s", message); return -1;
}
static int xr_check(struct application *app, XrResult result, const char *operation) {
    if (!XR_FAILED(result) && result!=XR_SESSION_LOSS_PENDING) return 0;
    snprintf(app->error, sizeof app->error, "%s failed (%d)", operation, (int)result); return -1;
}
#define XR_CHECK(app, call) do { if (xr_check((app), (call), #call)) return -1; } while (0)

static int write_all(const void *buffer, size_t length) {
    const unsigned char *p = buffer;
    int64_t deadline = monotonic_ns() + 1000000000;
    while (length) {
        ssize_t n = write(STDOUT_FILENO, p, length);
        if (n > 0) { p += n; length -= (size_t)n; continue; }
        if (n < 0 && errno == EINTR && !stopped) continue;
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK) && !stopped && monotonic_ns() < deadline) {
            struct pollfd fd = {.fd=STDOUT_FILENO,.events=POLLOUT};
            if (poll(&fd,1,20) < 0 && errno != EINTR) return -1;
            continue;
        }
        return -1;
    }
    return 0;
}
static int response(int status, const void *payload, uint32_t length) {
    unsigned char header[8]; write_u32(header,(uint32_t)status); write_u32(header+4,length);
    if (queue_replies) {
        struct application *app=queue_replies;
        if ((size_t)length+sizeof header>sizeof app->replies-app->reply_length)
            return failure(app,"Too many pending overlay replies");
        memcpy(app->replies+app->reply_length,header,sizeof header);app->reply_length+=sizeof header;
        if (length) {memcpy(app->replies+app->reply_length,payload,length);app->reply_length+=length;}
        return 0;
    }
    return write_all(header,sizeof header) || (length && write_all(payload,length)) ? -1 : 0;
}
static int error_response(struct application *app) { return response(1,app->error,(uint32_t)strlen(app->error)); }

static int create_input(struct application *app) {
    struct pointer_input *in=&app->pointer;
    const char *hands[]={"/user/hand/left","/user/hand/right"};
    for (unsigned i=0;i<2;i++)
        XR_CHECK(app,xrStringToPath(app->instance,hands[i],&in->hand_paths[i]));
    XrActionSetCreateInfo set={.type=XR_TYPE_ACTION_SET_CREATE_INFO,
        .actionSetName="overlay_pointer",.localizedActionSetName="Overlay pointer"};
    XR_CHECK(app,xrCreateActionSet(app->instance,&set,&in->set));
    XrActionCreateInfo aim={.type=XR_TYPE_ACTION_CREATE_INFO,.actionName="aim",.localizedActionName="Aim",
        .actionType=XR_ACTION_TYPE_POSE_INPUT,.countSubactionPaths=2,.subactionPaths=in->hand_paths};
    XrActionCreateInfo select={.type=XR_TYPE_ACTION_CREATE_INFO,.actionName="select",.localizedActionName="Select",
        .actionType=XR_ACTION_TYPE_BOOLEAN_INPUT,.countSubactionPaths=2,.subactionPaths=in->hand_paths};
    XR_CHECK(app,xrCreateAction(in->set,&aim,&in->aim));
    XR_CHECK(app,xrCreateAction(in->set,&select,&in->select));

    const struct {const char *profile, *select;} profiles[]={
        {"/interaction_profiles/khr/simple_controller","select/click"},
        {"/interaction_profiles/htc/vive_controller","trigger/click"},
        {"/interaction_profiles/valve/index_controller","trigger/click"},
    };
    unsigned supported=0;
    for (unsigned p=0;p<sizeof profiles/sizeof profiles[0];p++) {
        XrActionSuggestedBinding bindings[4];
        for (unsigned i=0;i<2;i++) {
            char path[XR_MAX_PATH_LENGTH];
            bindings[2*i].action=in->aim;
            snprintf(path,sizeof path,"%s/input/aim/pose",hands[i]);
            XR_CHECK(app,xrStringToPath(app->instance,path,&bindings[2*i].binding));
            bindings[2*i+1].action=in->select;
            snprintf(path,sizeof path,"%s/input/%s",hands[i],profiles[p].select);
            XR_CHECK(app,xrStringToPath(app->instance,path,&bindings[2*i+1].binding));
        }
        XrInteractionProfileSuggestedBinding suggestion={.type=XR_TYPE_INTERACTION_PROFILE_SUGGESTED_BINDING,
            .countSuggestedBindings=4,.suggestedBindings=bindings};
        XR_CHECK(app,xrStringToPath(app->instance,profiles[p].profile,&suggestion.interactionProfile));
        XrResult result=xrSuggestInteractionProfileBindings(app->instance,&suggestion);
        if (result==XR_ERROR_PATH_UNSUPPORTED) continue;
        if (xr_check(app,result,"xrSuggestInteractionProfileBindings")) return -1;
        supported++;
    }
    if (!supported) return failure(app,"Runtime supports no compatible controller pointer bindings");
    XrSessionActionSetsAttachInfo attach={.type=XR_TYPE_SESSION_ACTION_SETS_ATTACH_INFO,
        .countActionSets=1,.actionSets=&in->set};
    XR_CHECK(app,xrAttachSessionActionSets(app->session,&attach));
    for (unsigned i=0;i<2;i++) {
        XrActionSpaceCreateInfo space={.type=XR_TYPE_ACTION_SPACE_CREATE_INFO,.action=in->aim,
            .subactionPath=in->hand_paths[i],.poseInActionSpace={.orientation={0,0,0,1}}};
        XR_CHECK(app,xrCreateActionSpace(app->session,&space,&in->spaces[i]));
    }
    return 0;
}

static int initialize(struct application *app) {
    uint32_t count = 0;
    XR_CHECK(app,xrEnumerateInstanceExtensionProperties(NULL,0,&count,NULL));
    if (!count || count > 4096) return failure(app,"Invalid OpenXR extension count");
    XrExtensionProperties *extensions = calloc(count,sizeof *extensions);
    if (!extensions) return failure(app,"Cannot allocate OpenXR extension list");
    for (uint32_t i=0;i<count;i++) extensions[i].type=XR_TYPE_EXTENSION_PROPERTIES;
    XrResult result = xrEnumerateInstanceExtensionProperties(NULL,count,&count,extensions);
    bool overlay = false, egl = false;
    if (XR_SUCCEEDED(result)) for (uint32_t i=0;i<count;i++) {
        overlay |= !strcmp(extensions[i].extensionName,XR_EXTX_OVERLAY_EXTENSION_NAME);
        egl |= !strcmp(extensions[i].extensionName,XR_MNDX_EGL_ENABLE_EXTENSION_NAME);
    }
    free(extensions);
    if (xr_check(app,result,"xrEnumerateInstanceExtensionProperties")) return -1;
    if (!overlay || !egl) return failure(app,"Runtime must support XR_EXTX_overlay and XR_MNDX_egl_enable; no scene-session fallback");
    const char *names[] = {XR_EXTX_OVERLAY_EXTENSION_NAME,XR_MNDX_EGL_ENABLE_EXTENSION_NAME};
    XrInstanceCreateInfo create = {.type=XR_TYPE_INSTANCE_CREATE_INFO,.enabledExtensionCount=2,.enabledExtensionNames=names};
    snprintf(create.applicationInfo.applicationName,XR_MAX_APPLICATION_NAME_SIZE,"SRanipal Linux calibration overlay");
    snprintf(create.applicationInfo.engineName,XR_MAX_ENGINE_NAME_SIZE,"sranipal-linux");
    create.applicationInfo.apiVersion=XR_MAKE_VERSION(1,0,0);
    XR_CHECK(app,xrCreateInstance(&create,&app->instance));
    XrSystemGetInfo system = {.type=XR_TYPE_SYSTEM_GET_INFO,.formFactor=XR_FORM_FACTOR_HEAD_MOUNTED_DISPLAY};
    XR_CHECK(app,xrGetSystem(app->instance,&system,&app->system));
    PFN_xrGetOpenGLGraphicsRequirementsKHR requirements_fn = NULL;
    XR_CHECK(app,xrGetInstanceProcAddr(app->instance,"xrGetOpenGLGraphicsRequirementsKHR",(PFN_xrVoidFunction *)&requirements_fn));
    if (!requirements_fn) return failure(app,"Runtime has no OpenGL graphics requirements function");
    XrGraphicsRequirementsOpenGLKHR requirements = {.type=XR_TYPE_GRAPHICS_REQUIREMENTS_OPENGL_KHR};
    XR_CHECK(app,requirements_fn(app->instance,app->system,&requirements));
    XrVersion version=XR_MAKE_VERSION(3,3,0);
    if (version<requirements.minApiVersionSupported) version=requirements.minApiVersionSupported;
    if (version>requirements.maxApiVersionSupported) return failure(app,"Runtime does not support the required OpenGL version");
    app->display=eglGetPlatformDisplay(EGL_PLATFORM_SURFACELESS_MESA,EGL_DEFAULT_DISPLAY,NULL);
    EGLint major,minor;
    if (app->display==EGL_NO_DISPLAY || !eglInitialize(app->display,&major,&minor))
        return failure(app,"Could not initialize a surfaceless EGL display");
    if (!eglBindAPI(EGL_OPENGL_API)) return failure(app,"Could not select EGL OpenGL");
    const EGLint attributes[]={EGL_SURFACE_TYPE,EGL_PBUFFER_BIT,EGL_RENDERABLE_TYPE,EGL_OPENGL_BIT,
                               EGL_RED_SIZE,8,EGL_GREEN_SIZE,8,EGL_BLUE_SIZE,8,EGL_ALPHA_SIZE,8,EGL_NONE};
    EGLint configs=0;
    if (!eglChooseConfig(app->display,attributes,&app->config,1,&configs) || configs!=1)
        return failure(app,"Could not select an EGL RGBA configuration");
    const EGLint context_attributes[]={EGL_CONTEXT_MAJOR_VERSION,(EGLint)XR_VERSION_MAJOR(version),
        EGL_CONTEXT_MINOR_VERSION,(EGLint)XR_VERSION_MINOR(version),
        EGL_CONTEXT_OPENGL_PROFILE_MASK,EGL_CONTEXT_OPENGL_CORE_PROFILE_BIT,EGL_NONE};
    app->context=eglCreateContext(app->display,app->config,EGL_NO_CONTEXT,context_attributes);
    const EGLint surface_attributes[]={EGL_WIDTH,1,EGL_HEIGHT,1,EGL_NONE};
    app->surface=eglCreatePbufferSurface(app->display,app->config,surface_attributes);
    if (app->context==EGL_NO_CONTEXT || app->surface==EGL_NO_SURFACE ||
        !eglMakeCurrent(app->display,app->surface,app->surface,app->context))
        return failure(app,"Could not create a surfaceless EGL OpenGL context");
    XrSessionCreateInfoOverlayEXTX layer = {.type=XR_TYPE_SESSION_CREATE_INFO_OVERLAY_EXTX,.sessionLayersPlacement=100};
    XrGraphicsBindingEGLMNDX binding = {.type=XR_TYPE_GRAPHICS_BINDING_EGL_MNDX,.next=&layer,
        .getProcAddress=(PFN_xrEglGetProcAddressMNDX)eglGetProcAddress,
        .display=app->display,.config=app->config,.context=app->context};
    XrSessionCreateInfo session = {.type=XR_TYPE_SESSION_CREATE_INFO,.next=&binding,.systemId=app->system};
    XR_CHECK(app,xrCreateSession(app->instance,&session,&app->session));
    XrReferenceSpaceCreateInfo space = {.type=XR_TYPE_REFERENCE_SPACE_CREATE_INFO,.referenceSpaceType=XR_REFERENCE_SPACE_TYPE_VIEW,
                                      .poseInReferenceSpace={.orientation={0,0,0,1}}};
    XR_CHECK(app,xrCreateReferenceSpace(app->session,&space,&app->view_space));
    if (app->pointer.enabled && create_input(app)) return -1;
    count=0;
    XR_CHECK(app,xrEnumerateSwapchainFormats(app->session,0,&count,NULL));
    if (!count || count>4096) return failure(app,"Invalid OpenXR swapchain format count");
    int64_t *formats=calloc(count,sizeof *formats);
    if (!formats) return failure(app,"Cannot allocate swapchain format list");
    result=xrEnumerateSwapchainFormats(app->session,count,&count,formats);
    if (XR_SUCCEEDED(result)) for (uint32_t i=0;i<count;i++) {
        if (formats[i]==GL_RGBA8) {app->format=GL_RGBA8;break;}
        if (formats[i]==GL_SRGB8_ALPHA8) app->format=GL_SRGB8_ALPHA8;
    }
    free(formats);
    if (xr_check(app,result,"xrEnumerateSwapchainFormats")) return -1;
    if (!app->format) return failure(app,"Runtime has no supported RGBA8 swapchain format");
    app->next_handle=1;
    return 0;
}

static void destroy_texture(struct overlay *overlay) {
    if (overlay->swapchain) xrDestroySwapchain(overlay->swapchain);
    free(overlay->images); overlay->images=NULL; overlay->swapchain=XR_NULL_HANDLE;
    overlay->image_count=0; overlay->uploaded=false;
}
static int create_texture(struct application *app, struct overlay *overlay, uint32_t width,uint32_t height) {
    XrSwapchainCreateInfo info={.type=XR_TYPE_SWAPCHAIN_CREATE_INFO,
        .usageFlags=XR_SWAPCHAIN_USAGE_SAMPLED_BIT|XR_SWAPCHAIN_USAGE_COLOR_ATTACHMENT_BIT|XR_SWAPCHAIN_USAGE_TRANSFER_DST_BIT,
        .format=app->format,.sampleCount=1,.width=width,.height=height,.faceCount=1,.arraySize=1,.mipCount=1};
    XR_CHECK(app,xrCreateSwapchain(app->session,&info,&overlay->swapchain));
    XR_CHECK(app,xrEnumerateSwapchainImages(overlay->swapchain,0,&overlay->image_count,NULL));
    if (!overlay->image_count || overlay->image_count>MAX_IMAGES) return failure(app,"Invalid swapchain image count");
    overlay->images=calloc(overlay->image_count,sizeof *overlay->images);
    if (!overlay->images) return failure(app,"Cannot allocate swapchain images");
    for (uint32_t i=0;i<overlay->image_count;i++) overlay->images[i].type=XR_TYPE_SWAPCHAIN_IMAGE_OPENGL_KHR;
    XR_CHECK(app,xrEnumerateSwapchainImages(overlay->swapchain,overlay->image_count,&overlay->image_count,
                                         (XrSwapchainImageBaseHeader *)overlay->images));
    overlay->width=width; overlay->height=height;
    return 0;
}
static void flip_rows(unsigned char *destination,const unsigned char *source,uint32_t width,uint32_t height) {
    size_t stride=(size_t)width*4;
    for (uint32_t y=0;y<height;y++) memcpy(destination+(size_t)y*stride,source+(size_t)(height-1-y)*stride,stride);
}
static int upload(struct application *app, struct overlay *overlay,const unsigned char *payload) {
    uint32_t width=read_u32(payload),height=read_u32(payload+4);
    struct overlay replacement={0};
    bool changed=!overlay->swapchain || width!=overlay->width || height!=overlay->height;
    struct overlay *texture=changed?&replacement:overlay;
    if (changed && create_texture(app,texture,width,height)) {destroy_texture(texture);return -1;}
    unsigned char *pixels=malloc((size_t)width*height*4);
    if (!pixels) {if (changed) destroy_texture(texture);return failure(app,"Cannot allocate texture upload");}
    flip_rows(pixels,payload+8,width,height);
    uint32_t index=0;
    XrSwapchainImageAcquireInfo acquire={.type=XR_TYPE_SWAPCHAIN_IMAGE_ACQUIRE_INFO};
    XrSwapchainImageWaitInfo wait={.type=XR_TYPE_SWAPCHAIN_IMAGE_WAIT_INFO,.timeout=1000000000};
    XrSwapchainImageReleaseInfo release={.type=XR_TYPE_SWAPCHAIN_IMAGE_RELEASE_INFO};
    XrResult result=xrAcquireSwapchainImage(texture->swapchain,&acquire,&index);
    /* Positive loss-pending is not a usable acquisition. Preserve it instead
     * of letting a subsequent successful wait conceal session loss. */
    if (result==XR_SUCCESS) result=xrWaitSwapchainImage(texture->swapchain,&wait);
    int status=0;
    if (result!=XR_SUCCESS || index>=texture->image_count) {
        status=failure(app,"Swapchain image acquisition/wait did not complete");
    } else {
        /* Runtime owns image storage. Upload top-origin bytes as bottom-origin
         * OpenGL rows; never reallocate the runtime texture with glTexImage. */
        glBindTexture(GL_TEXTURE_2D,texture->images[index].image);
        glPixelStorei(GL_UNPACK_ALIGNMENT,1);
        glTexSubImage2D(GL_TEXTURE_2D,0,0,0,(GLsizei)width,(GLsizei)height,GL_RGBA,GL_UNSIGNED_BYTE,pixels);
        GLenum error=glGetError();
        glFlush();
        result=xrReleaseSwapchainImage(texture->swapchain,&release);
        if (error!=GL_NO_ERROR) status=failure(app,"OpenGL texture upload failed");
        else status=xr_check(app,result,"xrReleaseSwapchainImage");
    }
    free(pixels);
    if (status) {if (changed) destroy_texture(texture);return -1;}
    if (changed) {
        destroy_texture(overlay);
        overlay->swapchain=replacement.swapchain;overlay->images=replacement.images;
        overlay->image_count=replacement.image_count;overlay->width=width;overlay->height=height;
    }
    overlay->uploaded=true;
    return 0;
}

static struct overlay *find_overlay(struct application *app,uint32_t handle) {
    if (!handle) return NULL;
    for (unsigned i=0;i<MAX_HANDLES;i++) if (app->overlays[i].handle==handle) return &app->overlays[i];
    return NULL;
}
enum pointer_edge { POINTER_DOWN=1, POINTER_UP=2, POINTER_CANCEL=3 };

static void cancel_hand(struct pointer_input *in,unsigned hand) {
    /* Discard queued edges for this hand. A later release cannot accept an
     * old down after disconnection, focus loss or replacing the target. */
    unsigned kept=0;
    for (unsigned i=0;i<in->count;i++)
        if (in->events[i].second!=hand) in->events[kept++]=in->events[i];
    in->count=kept;
    in->hands[hand]=(struct pointer_record){0,0,-1,-1};
    in->captured[hand]=false;
    in->events[in->count++]=(struct pointer_record){POINTER_CANCEL,hand,-1,-1};
}

static void reset_pointer(struct pointer_input *in) {
    in->count=0;
    cancel_hand(in,0);
    cancel_hand(in,1);
}

static bool point_on_panel(const struct overlay *panel,const XrPosef *pose,float *x,float *y) {
    /* Rotate the aim space's -Z ray, intersect it with the view-relative
     * quad and express the result in top-origin texture pixels. */
    XrQuaternionf q=pose->orientation;
    XrVector3f p=pose->position;
    float dx=-2*(q.x*q.z+q.w*q.y), dy=-2*(q.y*q.z-q.w*q.x);
    float dz=2*(q.x*q.x+q.y*q.y)-1;
    if (!(dz < -1e-6f)) return false;
    float t=(panel->position.z-p.z)/dz;
    if (!(t>=0)) return false;
    float scale=panel->width/panel->meters;
    float px=(p.x+t*dx-panel->position.x)*scale+panel->width*.5f;
    float py=panel->height*.5f-(p.y+t*dy-panel->position.y)*scale;
    if (!(px>=0 && px<panel->width && py>=0 && py<panel->height)) return false;
    *x=px;*y=py;
    return true;
}

static int sync_pointer(struct application *app,XrTime time) {
    struct pointer_input *in=&app->pointer;
    const struct overlay *panel=find_overlay(app,in->target);
    if (!in->enabled || !in->focused || !panel || !panel->visible || !panel->uploaded) return 0;
    XrActiveActionSet active={.actionSet=in->set};
    XrActionsSyncInfo sync={.type=XR_TYPE_ACTIONS_SYNC_INFO,.countActiveActionSets=1,.activeActionSets=&active};
    XrResult result=xrSyncActions(app->session,&sync);
    if (result==XR_SESSION_NOT_FOCUSED) {
        if (in->hands[0].first || in->hands[1].first) reset_pointer(in);
        return 0;
    }
    if (xr_check(app,result,"xrSyncActions")) return -1;
    for (unsigned i=0;i<2;i++) {
        XrActionStateGetInfo query={.type=XR_TYPE_ACTION_STATE_GET_INFO,.action=in->select,.subactionPath=in->hand_paths[i]};
        XrActionStateBoolean button={.type=XR_TYPE_ACTION_STATE_BOOLEAN};
        XR_CHECK(app,xrGetActionStateBoolean(app->session,&query,&button));
        query.action=in->aim;
        XrActionStatePose aim={.type=XR_TYPE_ACTION_STATE_POSE};
        XR_CHECK(app,xrGetActionStatePose(app->session,&query,&aim));
        XrSpaceLocation location={.type=XR_TYPE_SPACE_LOCATION};
        XrSpaceLocationFlags valid=XR_SPACE_LOCATION_POSITION_VALID_BIT|XR_SPACE_LOCATION_ORIENTATION_VALID_BIT;
        if (button.isActive && aim.isActive)
            XR_CHECK(app,xrLocateSpace(in->spaces[i],app->view_space,time,&location));
        struct pointer_record old=in->hands[i];
        if ((location.locationFlags&valid)!=valid) {
            if (old.first) cancel_hand(in,i);
            continue;
        }
        float x=-1,y=-1;
        bool hit=point_on_panel(panel,&location.pose,&x,&y);
        bool pressed=button.currentState==XR_TRUE;
        in->hands[i]=(struct pointer_record){1,pressed,x,y};
        if (!old.first || old.second==(uint32_t)pressed) continue; /* Ignore a trigger already held at activation. */
        if (pressed && !hit) continue;
        if (!pressed && !in->captured[i]) continue;
        /* Reserve headroom for two cancel markers, and fail closed on overrun. */
        if (in->count>=62) {reset_pointer(in);return 0;}
        in->events[in->count++]=(struct pointer_record){pressed?POINTER_DOWN:POINTER_UP,i,x,y};
        in->captured[i]=pressed;
    }
    return 0;
}

static void write_pointer_record(unsigned char *out,struct pointer_record r) {
    uint32_t x,y;
    memcpy(&x,&r.x,4);memcpy(&y,&r.y,4);
    write_u32(out,r.first);write_u32(out+4,r.second);write_u32(out+8,x);write_u32(out+12,y);
}

static int poll_pointer(struct pointer_input *in,uint32_t target) {
    if (in->target!=target) {
        reset_pointer(in);
        in->count=0; /* The receiver starts with an empty capture for a new quad. */
        in->target=target;
    }
    struct pointer_record edge={0,0,-1,-1};
    if (in->count) {
        edge=in->events[0];
        memmove(in->events,in->events+1,--in->count*sizeof in->events[0]);
    }
    unsigned char out[48];
    write_pointer_record(out,edge);
    write_pointer_record(out+16,in->hands[0]);
    write_pointer_record(out+32,in->hands[1]);
    return response(0,out,sizeof out);
}

static int validate_request(struct application *app,uint32_t operation,uint32_t handle,const unsigned char *data,uint32_t length) {
    if (length>MAX_PAYLOAD) return failure(app,"Request exceeds the 4 MiB limit");
    if (operation==1 || operation==8 || operation==9) {
        if (handle || length) return failure(app,"Command requires handle zero and no payload");
        return 0;
    }
    if (operation==10) {
        if (!app->pointer.enabled || !find_overlay(app,handle) || length)
            return failure(app,"Pointer poll requires --interactive, a live handle and no payload");
        return 0;
    }
    if (operation<2 || operation>7) return failure(app,"Unknown overlay operation");
    if (!find_overlay(app,handle)) return failure(app,"Unknown overlay handle");
    if (operation==3) {
        if (length!=4 || !isfinite(read_float(data)) || read_float(data)<=0 || read_float(data)>10)
            return failure(app,"Width must be finite and in (0,10] meters");
    } else if (operation==4) {
        if (length!=12) return failure(app,"Position requires three float32 coordinates");
        for (unsigned i=0;i<3;i++) if (!isfinite(read_float(data+4*i)) || fabsf(read_float(data+4*i))>100)
            return failure(app,"Position must be finite and bounded");
        if (read_float(data+8)>=0) return failure(app,"Headset-relative overlay must be in front of the headset");
    } else if (operation==7) {
        if (length<8) return failure(app,"Texture requires width, height and RGBA8 bytes");
        uint32_t width=read_u32(data),height=read_u32(data+4);
        if (!width || !height || width>4096 || height>4096 || (uint64_t)width*height*4+8!=length)
            return failure(app,"Invalid RGBA8 texture dimensions or length");
    } else if (length) return failure(app,"Command does not accept a payload");
    return 0;
}
static int command(struct application *app,uint32_t operation,uint32_t handle,const unsigned char *data,uint32_t length) {
    if (validate_request(app,operation,handle,data,length)) return error_response(app);
    struct overlay *overlay=find_overlay(app,handle);
    unsigned char output[4];
    if (handle==app->pointer.target && handle && (operation==2 || operation==3 || operation==4 || operation==6))
        reset_pointer(&app->pointer);
    switch (operation) {
    case 1:
        for (unsigned i=0;i<MAX_HANDLES;i++) if (!app->overlays[i].handle) {
            if (!app->next_handle) break;
            app->overlays[i]=(struct overlay){.handle=app->next_handle++,.meters=.025f,.position={0,0,-1}};
            write_u32(output,app->overlays[i].handle);return response(0,output,4);
        }
        failure(app,"Overlay handle limit reached");return error_response(app);
    case 2: destroy_texture(overlay);memset(overlay,0,sizeof *overlay);break;
    case 3: overlay->meters=read_float(data);break;
    case 4: overlay->position=(XrVector3f){read_float(data),read_float(data+4),read_float(data+8)};break;
    case 5:
        if (!overlay->uploaded) {
            failure(app,"Cannot show an overlay before uploading its texture");
            return error_response(app);
        }
        overlay->visible=true;break;
    case 6: overlay->visible=false;break;
    case 7:
        if (upload(app,overlay,data)) return -1; /* Fatal graphics failure: do not reuse an uncertain image. */
        break;
    case 8:
        if (!app->ipd_valid || monotonic_ns()-app->ipd_stamp>500000000) {
            failure(app,"No fresh valid binocular view poses for IPD");
            return response(2,app->error,(uint32_t)strlen(app->error));
        }
        {uint32_t bits;memcpy(&bits,&app->ipd,4);write_u32(output,bits);return response(0,output,4);}
    case 9: app->closing=true;break;
    case 10: return poll_pointer(&app->pointer,handle);
    default: return failure(app,"Unexpected validated command");
    }
    return response(0,NULL,0);
}

static int pump_input(struct application *app) {
    /* Bound work per render iteration so a large/partial upload never starves
     * the frame pump. The caller submits one command and waits for its reply. */
    size_t remaining=256u*1024u;
    while (!app->input_closed && remaining && app->used<MAX_PAYLOAD+12u) {
        size_t capacity=MAX_PAYLOAD+12u-app->used;
        if (capacity>remaining) capacity=remaining;
        ssize_t n=read(STDIN_FILENO,app->input+app->used,capacity);
        if (n>0) {app->used+=(size_t)n;remaining-=(size_t)n;}
        else if (n==0) {app->input_closed=true;break;}
        else if (errno==EINTR && !stopped) continue;
        else if (errno==EAGAIN || errno==EWOULDBLOCK) break;
        else return failure(app,"Reading overlay commands failed");
    }
    if (app->used>=12) {
        uint32_t operation=read_u32(app->input),handle=read_u32(app->input+4),length=read_u32(app->input+8);
        if (length>MAX_PAYLOAD) return failure(app,"Request exceeds the 4 MiB limit");
        size_t consumed=12u+(size_t)length;
        if (app->used>=consumed) {
            if (command(app,operation,handle,app->input+12,length)) return -1;
            app->used-=consumed;memmove(app->input,app->input+consumed,app->used);
            if (app->closing && app->used) return failure(app,"Unexpected data after overlay close request");
            /* A writer may close stdin while waiting for its final reply on stdout.
             * Submit this command's frame before acting on EOF. */
            return 0;
        }
    }
    if (app->input_closed) {
        if (app->used) return failure(app,"Overlay command stream ended with a partial request");
        app->closing=true;
    }
    return 0;
}
static int events(struct application *app) {
    for (unsigned i=0;i<64;i++) {
        XrEventDataBuffer event={.type=XR_TYPE_EVENT_DATA_BUFFER};
        XrResult result=xrPollEvent(app->instance,&event);
        if (result==XR_EVENT_UNAVAILABLE) return 0;
        if (xr_check(app,result,"xrPollEvent")) return -1;
        if (event.type==XR_TYPE_EVENT_DATA_INSTANCE_LOSS_PENDING) return failure(app,"OpenXR instance loss pending");
        if (event.type!=XR_TYPE_EVENT_DATA_SESSION_STATE_CHANGED) continue;
        const XrEventDataSessionStateChanged *state=(const XrEventDataSessionStateChanged *)&event;
        if (state->session!=app->session) continue;
        if (app->pointer.enabled) {
            bool focused=state->state==XR_SESSION_STATE_FOCUSED;
            if (app->pointer.focused && !focused) reset_pointer(&app->pointer);
            app->pointer.focused=focused;
        }
        if (state->state==XR_SESSION_STATE_READY && !app->running) {
            XrSessionBeginInfo begin={.type=XR_TYPE_SESSION_BEGIN_INFO,.primaryViewConfigurationType=XR_VIEW_CONFIGURATION_TYPE_PRIMARY_STEREO};
            XR_CHECK(app,xrBeginSession(app->session,&begin));app->running=true;
        } else if (state->state==XR_SESSION_STATE_STOPPING) {
            if (app->running) {XR_CHECK(app,xrEndSession(app->session));app->running=false;}
            return failure(app,"OpenXR overlay rendering session stopped");
        } else if (state->state==XR_SESSION_STATE_EXITING || state->state==XR_SESSION_STATE_LOSS_PENDING) {
            return failure(app,"OpenXR overlay session ended or was lost");
        }
    }
    return 0;
}
static int frame(struct application *app) {
    XrFrameWaitInfo wait={.type=XR_TYPE_FRAME_WAIT_INFO};
    XrFrameState state={.type=XR_TYPE_FRAME_STATE};
    XR_CHECK(app,xrWaitFrame(app->session,&wait,&state));
    XrFrameBeginInfo begin={.type=XR_TYPE_FRAME_BEGIN_INFO};
    XR_CHECK(app,xrBeginFrame(app->session,&begin));app->frame_started=true;
    app->frame_time=state.predictedDisplayTime;
    XrViewLocateInfo locate={.type=XR_TYPE_VIEW_LOCATE_INFO,.viewConfigurationType=XR_VIEW_CONFIGURATION_TYPE_PRIMARY_STEREO,
                            .displayTime=state.predictedDisplayTime,.space=app->view_space};
    XrViewState view_state={.type=XR_TYPE_VIEW_STATE};
    XrView views[2]={{.type=XR_TYPE_VIEW},{.type=XR_TYPE_VIEW}};
    uint32_t count=0;
    XrResult located=xrLocateViews(app->session,&locate,&view_state,2,&count,views);
    if (xr_check(app,located,"xrLocateViews")) return -1;
    app->ipd_valid=false;
    if (XR_SUCCEEDED(located) && count==2 && (view_state.viewStateFlags&XR_VIEW_STATE_POSITION_VALID_BIT)) {
        float x=views[0].pose.position.x-views[1].pose.position.x;
        float y=views[0].pose.position.y-views[1].pose.position.y;
        float z=views[0].pose.position.z-views[1].pose.position.z;
        float ipd=sqrtf(x*x+y*y+z*z);
        if (isfinite(ipd) && ipd>0) {
            app->ipd=ipd;app->ipd_valid=true;app->ipd_stamp=monotonic_ns();
        }
    }
    XrCompositionLayerQuad quads[MAX_HANDLES];
    const XrCompositionLayerBaseHeader *layers[MAX_HANDLES];
    count=0;
    bool render=state.shouldRender && !stopped && !app->closing;
    if (render && app->pointer.enabled && sync_pointer(app,state.predictedDisplayTime)) return -1;
    if (render) for (unsigned i=0;i<MAX_HANDLES;i++) {
        struct overlay *overlay=&app->overlays[i];
        if (!overlay->handle || !overlay->visible || !overlay->uploaded) continue;
        quads[count]=(XrCompositionLayerQuad){.type=XR_TYPE_COMPOSITION_LAYER_QUAD,
            .layerFlags=XR_COMPOSITION_LAYER_BLEND_TEXTURE_SOURCE_ALPHA_BIT|XR_COMPOSITION_LAYER_UNPREMULTIPLIED_ALPHA_BIT,
            .space=app->view_space,.eyeVisibility=XR_EYE_VISIBILITY_BOTH,
            .subImage={.swapchain=overlay->swapchain,.imageRect={.extent={(int32_t)overlay->width,(int32_t)overlay->height}}},
            .pose={.orientation={0,0,0,1},.position=overlay->position},
            .size={overlay->meters,overlay->meters*(float)overlay->height/(float)overlay->width}};
        layers[count]=(const XrCompositionLayerBaseHeader *)&quads[count];count++;
    }
    XrFrameEndInfo end={.type=XR_TYPE_FRAME_END_INFO,.displayTime=state.predictedDisplayTime,
        .environmentBlendMode=XR_ENVIRONMENT_BLEND_MODE_OPAQUE,.layerCount=count,.layers=count?layers:NULL};
    XrResult result=xrEndFrame(app->session,&end);app->frame_started=false;
    if (xr_check(app,result,"xrEndFrame")) return -1;
    if (!render && stopped && app->reply_length && !app->closing)
        return failure(app,"OpenXR overlay stopped before submitting the requested frame");
    if (app->ready && !state.shouldRender) return failure(app,"OpenXR overlay is no longer rendering");
    if (!app->ready && render) {
        app->ready=true;
        if (response(0,"SRXR1",5)) return failure(app,"Sending overlay startup response failed");
    }
    return 0;
}
static void cleanup(struct application *app) {
    if (app->frame_started) {
        XrFrameEndInfo end={.type=XR_TYPE_FRAME_END_INFO,.displayTime=app->frame_time,
                           .environmentBlendMode=XR_ENVIRONMENT_BLEND_MODE_OPAQUE};
        xrEndFrame(app->session,&end);
    }
    for (unsigned i=0;i<MAX_HANDLES;i++) destroy_texture(&app->overlays[i]);
    for (unsigned i=0;i<2;i++) if (app->pointer.spaces[i]) xrDestroySpace(app->pointer.spaces[i]);
    if (app->view_space) xrDestroySpace(app->view_space);
    /* Destroying our session releases only our layers; never request a change
     * to the main application's state or the compositor process. */
    if (app->session) xrDestroySession(app->session);
    if (app->pointer.set) xrDestroyActionSet(app->pointer.set);
    if (app->instance) xrDestroyInstance(app->instance);
    if (app->display!=EGL_NO_DISPLAY) {
        eglMakeCurrent(app->display,EGL_NO_SURFACE,EGL_NO_SURFACE,EGL_NO_CONTEXT);
        if (app->surface!=EGL_NO_SURFACE) eglDestroySurface(app->display,app->surface);
        if (app->context!=EGL_NO_CONTEXT) eglDestroyContext(app->display,app->context);
        eglTerminate(app->display);
    }
    free(app->input);
}

/* This branch performs no OpenXR, EGL or OpenGL calls. It tests the untrusted
 * framing/value boundary and texture row order without opening a runtime. */
static int self_test(void) {
    struct application app={0};unsigned char bytes[32]={0};
    app.overlays[0].handle=7;
    write_u32(bytes,0x12345678);
    if (read_u32(bytes)!=0x12345678) return 1;
    if (validate_request(&app,1,0,NULL,0) || !validate_request(&app,1,7,NULL,0)) return 2;
    if (!validate_request(&app,2,8,NULL,0) || validate_request(&app,2,7,NULL,0)) return 3;
    const uint32_t floats[]={0,0x7f800000,0x7fc00000,0xbf800000};
    for (unsigned i=0;i<4;i++) {write_u32(bytes,floats[i]);if (!validate_request(&app,3,7,bytes,4)) return 4;}
    write_u32(bytes,0x3f000000);if (validate_request(&app,3,7,bytes,4)) return 5;
    memset(bytes,0,sizeof bytes);write_u32(bytes+8,0xbf800000);
    if (validate_request(&app,4,7,bytes,12)) return 6;
    write_u32(bytes+8,0);if (!validate_request(&app,4,7,bytes,12)) return 7;
    write_u32(bytes,2);write_u32(bytes+4,2);
    if (validate_request(&app,7,7,bytes,24) || !validate_request(&app,7,7,bytes,23)) return 8;
    write_u32(bytes,UINT32_MAX);if (!validate_request(&app,7,7,bytes,24)) return 9;
    if (!validate_request(&app,7,7,bytes,MAX_PAYLOAD+1)) return 10;
    const unsigned char rows[8]={1,2,3,4,5,6,7,8};unsigned char flipped[8];
    flip_rows(flipped,rows,1,2);
    if (memcmp(flipped,rows+4,4) || memcmp(flipped+4,rows,4)) return 11;
    puts("{\"passed\":true,\"runtime_calls\":0,\"checks\":11}");return 0;
}
int main(int argc,char **argv) {
    if (argc==2 && !strcmp(argv[1],"--self-test")) return self_test();
    bool interactive=argc==2 && !strcmp(argv[1],"--interactive");
    if (argc!=1 && !interactive) {fputs("Usage: sranipal-linux-openxr-overlay [--self-test | --interactive]\n",stderr);return 2;}
    _Static_assert(sizeof(float)==4,"Protocol requires float32");
    struct sigaction handler={0};handler.sa_handler=stop_signal;
    sigemptyset(&handler.sa_mask);sigaction(SIGINT,&handler,NULL);sigaction(SIGTERM,&handler,NULL);
    signal(SIGPIPE,SIG_IGN);
    struct application app={.display=EGL_NO_DISPLAY,.context=EGL_NO_CONTEXT,.surface=EGL_NO_SURFACE};
    app.pointer.enabled=interactive;
    app.input=malloc(MAX_PAYLOAD+12u);
    int status=0;
    if (!app.input) {failure(&app,"Cannot allocate command buffer");status=-1;}
    for (int fd=0;!status && fd<=1;fd++) {
        int flags=fcntl(fd,F_GETFL);
        if (flags<0 || fcntl(fd,F_SETFL,flags|O_NONBLOCK)<0) status=failure(&app,"Cannot configure overlay pipes");
    }
    if (!status) status=initialize(&app);
    int64_t startup_deadline=monotonic_ns()+10000000000;
    while (!status && !stopped && !app.closing) {
        status=events(&app);
        if (status || app.closing) break;
        if (app.running) {
            if (app.ready) {
                queue_replies=&app;status=pump_input(&app);queue_replies=NULL;
            }
            if (!status) status=frame(&app);
            /* A successful command reply follows successful frame submission.
             * If rendering is lost, callers get the fatal error instead of an
             * acknowledgement for a target which could not be presented. */
            if (!status && app.reply_length) {
                if (write_all(app.replies,app.reply_length)) status=failure(&app,"Sending overlay reply failed");
                app.reply_length=0;
            }
        } else {
            struct pollfd fd={.fd=STDIN_FILENO,.events=POLLHUP};
            if (poll(&fd,1,10)>0 && (fd.revents&(POLLHUP|POLLERR))) app.closing=true;
        }
        if (!app.ready && monotonic_ns()>startup_deadline) status=failure(&app,"OpenXR overlay did not become ready before timeout");
    }
    if (status) error_response(&app);
    cleanup(&app);
    return status?1:0;
}
