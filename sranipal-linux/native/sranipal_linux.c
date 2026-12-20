#define _GNU_SOURCE
#define _POSIX_C_SOURCE 200809L
#include "sranipal_linux.h"
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdatomic.h>
#include <sys/stat.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/random.h>
#include <sys/inotify.h>
#include "headset_identity.h"
#include "user_config.h"
#include <sys/wait.h>
#include <spawn.h>
#include <dlfcn.h>
#include <limits.h>
#include <paths.h>
#include <signal.h>
#include <fcntl.h>
#include <unistd.h>
#include <time.h>
#include <math.h>
#include <errno.h>
#include <poll.h>
#include <arpa/inet.h>
#include <endian.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <pthread.h>

#if !defined(__x86_64__) && !defined(_M_X64)
#error "Only x86-64 hosts are supported"
#endif
#if !defined(__BYTE_ORDER__) || __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error "Only little-endian hosts are supported"
#endif

_Static_assert(sizeof(void*)==8,"Only x86-64 ABI is supported");
_Static_assert(sizeof(SRSingleEye)==48,"single eye ABI");
_Static_assert(sizeof(SREyeParameter)==8,"eye parameter ABI");
_Static_assert(sizeof(SRVerbose)==200,"verbose ABI");
_Static_assert(sizeof(SREyeDataV2)==240,"eye ABI");
_Static_assert(sizeof(SREyeData)==216,"eye v1 ABI");
_Static_assert(offsetof(SREyeData,verbose)==16,"eye v1 verbose offset");
_Static_assert(offsetof(SREyeDataV2,verbose)==16,"eye verbose offset");
_Static_assert(offsetof(SREyeDataV2,left_expression)==216,"eye expression offset");
_Static_assert(sizeof(SRLipDataV2)==256,"lip ABI");
/* Transport v1: LE magic[8], kind u32, length u32, monotonic_ns u64,
 * then raw EyeData_v2, or frame i32/time i32/60 floats for lips (no pointer).
 * Files are published by atomic rename, never updated in place. */
typedef struct { char magic[8]; uint32_t kind,length; uint64_t ns; } Header;
typedef struct { int32_t frame,time; float weights[60]; } LipWire;
typedef struct { int32_t frame,time; float weights[27]; } LipWireV1;
typedef struct { SRVerbose verbose; float values[6]; unsigned char image[20000]; } EyeAux;
static atomic_int eye_initialized,eye_v1_initialized,lip_initialized,lip_v1_initialized;
static atomic_int registered_context_ready;
enum { SNAPSHOT_EYE = 1, SNAPSHOT_LIP = 2, SNAPSHOT_INDEPENDENT_FACIAL = 4, SNAPSHOT_EYE_PROBE_PENDING = 8,
       SNAPSHOT_FACIAL_OFFER = 0x4c46, SNAPSHOT_EYE_PROBE = 0x4c45 };
static atomic_int snapshot_capabilities;
static int supports_snapshot(int family) {
    return (atomic_load(&snapshot_capabilities) & family) != 0;
}
static int hosted_eye_identity(int *available);
typedef struct { uint16_t master, alive; } RuntimePorts;
static int32_t ensure_runtime_connection(int module_initialization);
static void refresh_runtime_context(void);
static int retire_eye_callbacks(int version);
static void release_eye_callbacks_locked(int version);
static void clear_eye_subscriptions_locked(void);
static void wait_for_retired_callbacks(int version);
_Static_assert(sizeof(Header)==24,"transport header ABI");
_Static_assert(sizeof(LipWire)==248,"lip transport ABI");
_Static_assert(sizeof(LipWireV1)==116,"legacy lip transport ABI");
_Static_assert(sizeof(EyeAux)==20224,"eye auxiliary transport ABI");
_Static_assert(offsetof(SRLipData,weights)==16,"legacy lip weights offset");
static int valid_vector3(const SRVector3 *v) {
    return isfinite(v->x) && isfinite(v->y) && isfinite(v->z);
}
static int valid_eye(const SRSingleEye *e) {
    /* Preserve all validity bits; the bridge does not assign their meaning. */
    return valid_vector3(&e->origin_mm) && valid_vector3(&e->direction)
        && isfinite(e->pupil_diameter_mm) && isfinite(e->openness)
        && isfinite(e->pupil_position.x) && isfinite(e->pupil_position.y);
}
static int valid_expression(const SRExpression *e) {
    return isfinite(e->wide) && isfinite(e->squeeze) && isfinite(e->frown);
}
static int valid_eye_aux(const EyeAux *aux) {
    for(size_t i=0; i<6; ++i) if(!isfinite(aux->values[i])) return 0;
    return valid_eye(&aux->verbose.left) && valid_eye(&aux->verbose.right)
        && valid_eye(&aux->verbose.combined.eye) && aux->verbose.combined.convergence_valid<=1
        && isfinite(aux->verbose.combined.convergence_mm)
        && aux->verbose.improvements.count>=0 && aux->verbose.improvements.count<=10;
}
static int valid_frame(uint32_t kind,const void *frame) {
    if(kind==2) {
        const SREyeDataV2 *e=frame;
        return e->no_user<=1 && e->verbose.combined.convergence_valid<=1
            && e->verbose.improvements.count>=0 && e->verbose.improvements.count<=10
            && valid_eye(&e->verbose.left) && valid_eye(&e->verbose.right)
            && valid_eye(&e->verbose.combined.eye)
            && isfinite(e->verbose.combined.convergence_mm)
            && valid_expression(&e->left_expression) && valid_expression(&e->right_expression);
    }
    if(kind==3) {
        const LipWire *l=frame;
        for(size_t i=0;i<60;i++) if(!isfinite(l->weights[i])) return 0;
        return 1;
    }
    if(kind==4) {
        const LipWireV1 *l=frame;
        for(size_t i=0;i<27;i++) if(!isfinite(l->weights[i])) return 0;
        return 1;
    }
    return 0;
}

#define LIP_PREVIEW_SIZE 320000
static int read_exact(int fd,void *out,size_t length) {
    unsigned char *p=out;
    while(length) {
        ssize_t n=read(fd,p,length);
        if(n<0 && errno==EINTR) continue;
        if(n==0) { errno=ECONNRESET; return 0; }
        if(n<0) return 0;
        p+=n;length-=(size_t)n;
    }
    return 1;
}
typedef struct { dev_t device; ino_t inode; uint64_t ns; } FrameIdentity;

static const char *frame_directory(char *path, size_t size) {
    const char *dir = getenv("SRANIPAL_LINUX_FRAME_DIR");
    if(dir) return dir;
    const char *runtime = getenv("XDG_RUNTIME_DIR");
    if(!runtime) return NULL;
    int n = snprintf(path, size, "%s/sranipal-linux", runtime);
    return n >= 0 && (size_t)n < size ? path : NULL;
}

/* The running launcher owns an exclusive lock on a fully published record.
 * An unlocked record can outlive its process and must never select a port. */
static RuntimePorts discover_runtime_ports(const char *required_record) {
    RuntimePorts ports = {0};
    char buffer[4096];
    const char *dir = frame_directory(buffer, sizeof buffer);
    if(!dir) return ports;
    int root = open(dir, O_DIRECTORY | O_RDONLY | O_CLOEXEC);
    if(root < 0) return ports;
    struct stat st;
    if(fstat(root, &st) == 0 && st.st_uid == getuid() && !(st.st_mode & 022)) {
        const char *names[] = {"eye.ports", "lip.ports"};
        for(size_t i=0; i<2; ++i) {
            if(required_record && strcmp(required_record, names[i])) continue;
            int fd = openat(root, names[i], O_RDONLY | O_CLOEXEC | O_NONBLOCK | O_NOFOLLOW);
            if(fd < 0) continue;
            struct { char magic[8]; RuntimePorts ports; } record;
            if(fstat(fd, &st) == 0 && S_ISREG(st.st_mode) && st.st_uid == getuid() &&
               !(st.st_mode & 022) && st.st_size == sizeof record &&
               read_exact(fd, &record, sizeof record) && !memcmp(record.magic, "SRPORT01", 8) &&
               record.ports.master && record.ports.alive && record.ports.master != record.ports.alive &&
               flock(fd, LOCK_SH | LOCK_NB) < 0 && errno == EWOULDBLOCK)
                ports = record.ports;
            close(fd);
            if(ports.master) break;
        }
    }
    close(root);
    return ports;
}

enum { FRAME_READ_FAILED, FRAME_READ_OK, FRAME_READ_WITH_PREVIEW, FRAME_READ_MEASUREMENTS };

static int read_frame_full(uint32_t kind,void *out,size_t length,FrameIdentity *identity,void *preview,EyeAux *eye_aux,int require_preview) {
    char directory[4096],path[4096];
    const char *dir=frame_directory(directory,sizeof directory);
    if(!dir) return 0;
    const char *name=kind==2?"eye":kind==4?"lip-v1":"lip";
    int n=snprintf(path,sizeof path,"%s/%s.frame",dir,name);
    if(n<0 || (size_t)n>=sizeof path) return 0;
    int fd=open(path,O_RDONLY|O_CLOEXEC|O_NOFOLLOW|O_NONBLOCK);
    if(fd<0) return 0;
    struct stat st; Header h; struct timespec ts;
    int ok=fstat(fd,&st)==0 && S_ISREG(st.st_mode) && st.st_uid==getuid()
        && read_exact(fd,&h,sizeof h)
        && memcmp(h.magic,"SRLINUX1",8)==0 && h.kind==kind
        && (h.length==length || ((kind==3 || kind==4) && h.length==length+LIP_PREVIEW_SIZE)
            || (kind==2 && (h.length==length+sizeof(SRVerbose) || h.length==length+sizeof(EyeAux)
                           || h.length==length+sizeof(EyeAux)+30*sizeof(float))))
        && st.st_size==(off_t)(sizeof h+h.length);
    int measurement_only = ok && kind == 2 && h.length == length+sizeof(SRVerbose);
    if(ok && require_preview && (h.length==length || measurement_only)) ok=0;
    if(ok) {
        clock_gettime(CLOCK_MONOTONIC,&ts);
        uint64_t now=(uint64_t)ts.tv_sec*1000000000ULL+(uint64_t)ts.tv_nsec;
        ok=h.ns<=now && now-h.ns<=500000000ULL;
    }
    if(ok) ok=read_exact(fd,out,length);
    if(ok) ok=valid_frame(kind,out);
    if(ok && preview && h.length==length+LIP_PREVIEW_SIZE) {
        void *image=malloc(LIP_PREVIEW_SIZE);
        if(!image) ok=0;
        else { ok=read_exact(fd,image,LIP_PREVIEW_SIZE);if(ok) memcpy(preview,image,LIP_PREVIEW_SIZE);free(image); }
    }
    if(ok && measurement_only) {
        SRVerbose measured;
        ok = read_exact(fd, &measured, sizeof measured) &&
             memcmp(&measured, &((SREyeDataV2 *)out)->verbose, sizeof measured) == 0;
        if(ok && eye_aux) eye_aux->verbose = measured;
    } else if(ok && eye_aux && h.length!=length) {
        if(kind!=2 || !read_exact(fd,eye_aux,sizeof(EyeAux))) ok=0;
        else ok = valid_eye_aux(eye_aux);
    }
    if(ok && identity) *identity=(FrameIdentity){st.st_dev,st.st_ino,h.ns};
    close(fd);
    if(!ok) return FRAME_READ_FAILED;
    if(measurement_only) return FRAME_READ_MEASUREMENTS;
    return (preview || eye_aux) && h.length!=length ? FRAME_READ_WITH_PREVIEW : FRAME_READ_OK;
}
static int read_frame(uint32_t kind,void *out,size_t length) { return read_frame_full(kind,out,length,NULL,NULL,NULL,0) != FRAME_READ_FAILED; }
static atomic_int configured_eye_enabled = 1, default_eye_enabled = 1;
static int eye_tracking_disabled(void) {
    const char *enabled = getenv("SRANIPAL_LINUX_EYE_ENABLED");
    return (enabled && strcmp(enabled, "0") == 0) ||
           !atomic_load(getenv("SRANIPAL_LINUX_USER_CONFIG") ? &configured_eye_enabled : &default_eye_enabled);
}

static void request_eye_agreement(void);

static int32_t refresh_eye_configuration(int check_agreement) {
    const char *explicit_path = getenv("SRANIPAL_LINUX_USER_CONFIG");
    const char *path = explicit_path;
    char default_path[PATH_MAX];
    if(!path && default_eye_user_config_path(default_path, sizeof default_path)) path = default_path;
    int accepted = 0, enabled = 0;
    if(path) read_eye_user_config(path,&accepted,&enabled);
    if(check_agreement && !accepted) {
        request_eye_agreement();
        if(path) read_eye_user_config(path,&accepted,&enabled);
        if(!accepted) return 1035;
    }
    atomic_store(explicit_path ? &configured_eye_enabled : &default_eye_enabled, enabled);
    return eye_tracking_disabled() ? SR_EYE_TRACKING_DISABLED : SR_WORK;
}

static int32_t start_host_modules(int type);
static int32_t change_facial_driver(int enable);
static int32_t ensure_combined_face_producer(int type);
static void negotiate_eye_snapshots(void);
static int fresh_lip_frame(int type);
static int32_t release_host_modules(int type);
static int host_module_status(int family, int32_t *value, int32_t *error);
static int hosted_eye_data(int type, void *data, void *image, float *values, int32_t *status);
static int hosted_lip_data(int type, void *data, void *image, int32_t *status);

int32_t Initial(int32_t type,void *config) {
    (void)config;
    /* The SDK establishes its context before dispatching the module type.
     * A configured host selects IPC; existing frame-only installations remain
     * usable without starting a registration service. */
    const char *setting = getenv("SRANIPAL_LINUX_MASTER_PORT");
    const char *ini = getenv("SRANIPAL_LINUX_RUNTIME_CONFIG");
    const char *profile = getenv("SRANIPAL_LINUX_AUTOSTART");
    int facial = type == 1 || type == 3;
    int combined_face = facial && !setting && !ini && profile && !strcmp(profile, "both");
    /* Keep the eye host's full SDK lifecycle when it is already available.
     * A cold eye service has no port until Tobii starts streaming. In that
     * case the facial service itself can supply the requested SDK frames. */
    if(combined_face && !atomic_load(&registered_context_ready) && !discover_runtime_ports("eye.ports").master) {
        int32_t status = ensure_combined_face_producer(type);
        if(status != SR_WORK) return status;
        atomic_store(type == 1 ? &lip_v1_initialized : &lip_initialized, 1);
        return SR_WORK;
    }
    int hosted = setting || ini || profile || atomic_load(&registered_context_ready) ||
                 discover_runtime_ports(NULL).master;
    if(hosted) {
        int32_t status = ensure_runtime_connection(1);
        if(status != SR_WORK) return status;
    }
    if(type == 0) {
        int32_t status = refresh_eye_configuration(1);
        if(status != SR_WORK) return status;
    }
    if(hosted) {
        if(type == 0 || type == 2) negotiate_eye_snapshots();
        if(combined_face && !supports_snapshot(SNAPSHOT_LIP)) {
            int32_t status = ensure_combined_face_producer(type);
            if(status != SR_WORK) return status;
        }
        if(combined_face && supports_snapshot(SNAPSHOT_INDEPENDENT_FACIAL)) {
            /* The shared eye host can already have an independent facial source.
             * If it still needs one, preserve the combined profile's activation. */
            int32_t status = start_host_modules(type);
            if(status != SR_DEVICE_NOT_FOUND) return status;
            status = ensure_combined_face_producer(type);
            if(status != SR_WORK) return status;
        }
        if(type == 4) return change_facial_driver(1);
        if(type >= 0 && type <= 3) return start_host_modules(type);
    }
    if(type==0) { SREyeDataV2 d; int ok=read_frame(2,&d,sizeof d); atomic_store(&eye_v1_initialized,ok); return ok?SR_WORK:SR_DEVICE_NOT_FOUND; }
    if(facial) {
        int ok = fresh_lip_frame(type);
        atomic_store(type == 1 ? &lip_v1_initialized : &lip_initialized, ok);
        return ok ? SR_WORK : SR_DEVICE_NOT_FOUND;
    }
    if(type==2) { SREyeDataV2 d; int ok=read_frame(2,&d,sizeof d); atomic_store(&eye_initialized,ok); return ok?SR_WORK:SR_DEVICE_NOT_FOUND; }
    return SR_INVALID_INPUT;
}
int32_t Release(int32_t type) {
    if(type == 4) return change_facial_driver(0);
    if(type < 0 || type > 3) return SR_INVALID_INPUT;
    int32_t result = release_host_modules(type);
    if(type == 0 || type == 2) wait_for_retired_callbacks(type == 2);
    return result;
}
/* Status is based on the bridge's initialization and fresh transport data;
 * it does not attest to device connectivity or calibrated tracking. */
int32_t GetStatus(int32_t module,int32_t *status) {
    int eye=atomic_load(&eye_initialized)||atomic_load(&eye_v1_initialized);
    int lip=atomic_load(&lip_initialized)||atomic_load(&lip_v1_initialized);
    if(!eye && !lip && !atomic_load(&registered_context_ready)) return SR_NOT_INITIAL;
    if(!status) return SR_NULL_POINTER;
    int32_t peer_error;
    if(host_module_status(module, status, &peer_error)) return peer_error;
    if(module!=0 && module!=1) return SR_INVALID_INPUT;
    int initialized=module==0?eye:lip,valid=0;
    if(initialized && module==0) { SREyeDataV2 frame;valid=read_frame(2,&frame,sizeof frame); }
    if(initialized && module==1) {
        if(atomic_load(&lip_initialized)) { LipWire frame;valid=read_frame(3,&frame,sizeof frame); }
        if(!valid && atomic_load(&lip_v1_initialized)) { LipWireV1 frame;valid=read_frame(4,&frame,sizeof frame); }
    }
    *status=!initialized?SR_STATUS_IDLE:valid?SR_STATUS_WORKING:SR_STATUS_ERROR;
    return SR_WORK;
}
int32_t IsViveProEye(void) {
    int identity = headset_identity();
    if(identity >= 0) return identity;
    if(hosted_eye_identity(&identity)) return identity;
    SREyeDataV2 frame;
    return read_frame(2, &frame, sizeof frame);
}
/* Report this implementation's version, not a Windows vendor release. */
int32_t SRanipal_GetVersion(const char **value) {
    if(!value) return SR_NULL_POINTER;
    *value="0.1.0-linux";
    return SR_WORK;
}
static int camera_only_eye(int type);
static int32_t extension_frame(int type, void *frame, size_t base, void *lip_image,
                               EyeAux *eye_aux, int *camera_only, int *result);

int32_t GetEyeData_v2(SREyeDataV2 *data) {
    refresh_runtime_context();
    if(eye_tracking_disabled()) return SR_EYE_TRACKING_DISABLED;
    if(!atomic_load(&eye_initialized)) return SR_NOT_INITIAL;
    if(!data) return SR_NULL_POINTER;
    int32_t status;
    if(hosted_eye_data(2, data, NULL, NULL, &status)) return status;
    int camera_only = camera_only_eye(2);
    SREyeDataV2 frame;
    EyeAux auxiliary;
    int result = read_frame_full(2, &frame, sizeof frame, NULL, NULL, camera_only ? &auxiliary : NULL, 0);
    if(!result || (camera_only && result == FRAME_READ_OK)) return SR_DATA_NOT_FOUND;
    if(camera_only || result == FRAME_READ_MEASUREMENTS) {
        data->frame_sequence = frame.frame_sequence;
        data->timestamp = frame.timestamp;
        data->verbose = camera_only ? auxiliary.verbose : frame.verbose;
    } else {
        *data = frame;
    }
    return SR_WORK;
}
int32_t SRanipalLinux_GetEyeFrameWithPreview(SREyeDataV2 *data, void *image, int32_t size, int32_t *has_image) {
    int32_t has_expression;
    return SRanipalLinux_GetEyeFrameCapabilities(data, image, size, has_image, &has_expression);
}
int32_t SRanipalLinux_GetEyeFrameCapabilities(SREyeDataV2 *data, void *image, int32_t size, int32_t *has_image, int32_t *has_expression) {
    refresh_runtime_context();
    if(eye_tracking_disabled()) return SR_EYE_TRACKING_DISABLED;
    if(!atomic_load(&eye_initialized)) return SR_NOT_INITIAL;
    if(!data || !image || !has_image || !has_expression) return SR_NULL_POINTER;
    EyeAux auxiliary;
    if(size < (int32_t)sizeof auxiliary.image) return SR_INVALID_INPUT;
    SREyeDataV2 frame;
    int camera_only, result;
    int32_t status = extension_frame(2, &frame, sizeof frame, NULL, &auxiliary, &camera_only, &result);
    if(status != SR_WORK) return status;
    if(camera_only && result == FRAME_READ_OK) return SR_DATA_NOT_FOUND;
    if(camera_only) {
        data->frame_sequence = frame.frame_sequence;
        data->timestamp = frame.timestamp;
        data->verbose = auxiliary.verbose;
    } else {
        *data = frame;
    }
    *has_image = result == FRAME_READ_WITH_PREVIEW;
    *has_expression = !camera_only && result != FRAME_READ_MEASUREMENTS;
    if(*has_image) memcpy(image, auxiliary.image, sizeof auxiliary.image);
    return SR_WORK;
}

static void project_legacy_eye(SREyeDataV2 *frame, const EyeAux *aux) {
    frame->verbose = aux->verbose;
    frame->no_user = aux->values[0] > 0;
    frame->verbose.left.openness = aux->values[2];
    frame->verbose.right.openness = aux->values[3];
}

int32_t GetEyeData(SREyeData *data) {
    refresh_runtime_context();
    if(eye_tracking_disabled()) return SR_EYE_TRACKING_DISABLED;
    if(!atomic_load(&eye_v1_initialized)) return SR_NOT_INITIAL;
    if(!data) return SR_NULL_POINTER;
    int32_t status;
    if(hosted_eye_data(0, data, NULL, NULL, &status)) return status;
    int camera_only = camera_only_eye(0);
    SREyeDataV2 d;
    EyeAux aux;
    int result = read_frame_full(2,&d,sizeof d,NULL,NULL,&aux,0);
    if(!result || (camera_only && result == FRAME_READ_OK)) return SR_DATA_NOT_FOUND;
    if(camera_only || result == FRAME_READ_MEASUREMENTS) {
        d.verbose = aux.verbose;
    } else {
        if(result == FRAME_READ_WITH_PREVIEW) project_legacy_eye(&d,&aux);
        data->no_user = d.no_user;
    }
    data->frame_sequence=d.frame_sequence;
    data->timestamp=d.timestamp;
    data->verbose=d.verbose;
    return SR_WORK;
}
/* Caller supplies pointers to buffers of 20,000 image bytes and six floats. */
int32_t GetEyeDataAndImage(SREyeData *data,void **image,float **values) {
    refresh_runtime_context();
    if(!atomic_load(&eye_v1_initialized)) return SR_NOT_INITIAL;
    if(!data || !image || !values || !*image || !*values) return SR_NULL_POINTER;
    int32_t status;
    if(hosted_eye_data(0, data, *image, *values, &status)) return status;
    SREyeDataV2 d;EyeAux aux;
    int result = read_frame_full(2,&d,sizeof d,NULL,NULL,&aux,0);
    if(result != FRAME_READ_WITH_PREVIEW && result != FRAME_READ_MEASUREMENTS) return SR_DATA_NOT_FOUND;
    /* Camera field 3 is retrieved before the legacy prediction fields. */
    data->verbose=aux.verbose;
    if(result == FRAME_READ_MEASUREMENTS || camera_only_eye(0)) return SR_DATA_NOT_FOUND;
    data->no_user=(uint8_t)(aux.values[0]>0);data->frame_sequence=d.frame_sequence;
    data->timestamp=d.timestamp;
    memcpy(*image,aux.image,sizeof aux.image);memcpy(*values,aux.values,sizeof aux.values);
    return SR_WORK;
}

/* Same-user Unix socket: magic[8], operation u32, value f64; reply i32+f64.
 * Calls wait at most 500ms; a timed-out set may have been applied. */
static int64_t monotonic_ms(void) {
    struct timespec t;
    if(clock_gettime(CLOCK_MONOTONIC,&t)!=0) return -1;
    return (int64_t)t.tv_sec*1000+t.tv_nsec/1000000;
}
static int wait_socket(int fd,short events,int64_t deadline) {
    for(;;) {
        int64_t now=monotonic_ms();
        if(now<0) return 0;
        if(now>=deadline) { errno=ETIMEDOUT; return 0; }
        struct pollfd p={.fd=fd,.events=events};
        int n=poll(&p,1,(int)(deadline-now));
        if(n>0) {
            if(p.revents&events) return 1;
            errno=ECONNRESET;
            return 0;
        }
        if(n==0) { errno=ETIMEDOUT; return 0; }
        if(errno!=EINTR) return 0;
    }
}
static int transfer_socket(int fd,void *buffer,size_t length,int sending,int64_t deadline) {
    unsigned char *p=buffer;
    while(length) {
        if(!wait_socket(fd,sending?POLLOUT:POLLIN,deadline)) return 0;
        ssize_t n=sending?send(fd,p,length,MSG_NOSIGNAL):recv(fd,p,length,0);
        if(n<0 && (errno==EINTR || errno==EAGAIN || errno==EWOULDBLOCK)) continue;
        if(n==0) { errno=ECONNRESET; return 0; }
        if(n<0) return 0;
        p+=n;length-=(size_t)n;
    }
    return 1;
}
/* Explicit runtime context, independent of eye/lip frame initialization. */
static pthread_mutex_t context_mutex = PTHREAD_MUTEX_INITIALIZER;
static int context_fd = -1;
static uint64_t context_generation;
static int facial_driver_id = -1;
static int32_t hosted_camera[4] = {-1,-1,-1,-1};
static int32_t hosted_prediction[4] = {-1,-1,-1,-1};
/* SDK globals are stored independently of per-selector initialized flags.
 * Initial writes them directly, rollback clears selected globals to -1, and
 * Release retains them. A context's lifetime is longer than SDK readiness. */
static int32_t sdk_camera[2];
static int32_t sdk_prediction[4];
static atomic_int hosted_module_seen[4];
static int wearable_only_prediction[4];
/* A predictor can remain owned while a returning tracker supplies only measurements. */
static int wearable_layout[4];
static int64_t next_layout_check[4];
static int layout_query_unsupported;
static void refresh_eye_layout_locked(int type);
/* The eye SDK stores the prediction capability selected by its last eye
 * Initial. Explicit context creation starts with just the camera handler. */
static int callback_prediction_enabled;
static atomic_int *const initialized_modules[4] = {
    &eye_v1_initialized, &lip_v1_initialized, &eye_initialized, &lip_initialized
};

static int camera_only_eye(int type) {
    pthread_mutex_lock(&context_mutex);
    int camera_only = hosted_camera[type] >= 0 && hosted_prediction[type] < 0;
    pthread_mutex_unlock(&context_mutex);
    return camera_only;
}

/* All module IDs belong to this particular connection. */
static void drop_context_locked(void) {
    ++context_generation;
    layout_query_unsupported = 0;
    if(context_fd >= 0) {
        retire_eye_callbacks(0);
        retire_eye_callbacks(1);
        clear_eye_subscriptions_locked();
        callback_prediction_enabled = 0;
    }
    if(context_fd >= 0) close(context_fd);
    context_fd = -1;
    facial_driver_id = -1;
    for(int type = 0; type < 4; ++type) {
        if(hosted_module_seen[type] || hosted_camera[type] >= 0) {
            atomic_store(initialized_modules[type], 0);
        }
        hosted_camera[type] = hosted_prediction[type] = -1;
        sdk_prediction[type] = 0;
        hosted_module_seen[type] = 0;
        wearable_only_prediction[type] = wearable_layout[type] = 0;
        next_layout_check[type] = 0;
    }
    sdk_camera[0] = sdk_camera[1] = 0;
    /* Retire hosted module readiness before exposing the file-only route. */
    atomic_store(&snapshot_capabilities, 0);
    atomic_store(&registered_context_ready, 0);
}
static pid_t context_pid;
/* Called under context_mutex, so the master has no outstanding request. */
static int context_peer_idle_locked(void) {
    if(context_pid != getpid()) return 0;
    char byte;
    ssize_t ready;
    do {
        ready = recv(context_fd, &byte, 1, MSG_PEEK | MSG_DONTWAIT);
    } while(ready < 0 && errno == EINTR);
    return ready < 0 && (errno == EAGAIN || errno == EWOULDBLOCK);
}

static void refresh_runtime_context(void) {
    if(!atomic_load(&registered_context_ready)) return;
    pthread_mutex_lock(&context_mutex);
    if(context_fd >= 0 && !context_peer_idle_locked()) drop_context_locked();
    pthread_mutex_unlock(&context_mutex);
}
static uint16_t context_sequence;
static uint32_t transport_sequence;

static int context_open(int port, int64_t deadline) {
    struct sockaddr_in address = {.sin_family = AF_INET,
        .sin_addr.s_addr = htonl(INADDR_LOOPBACK), .sin_port = htons((uint16_t)port)};
    int fd = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    if(fd < 0) return -1;
    if(connect(fd, (struct sockaddr *)&address, sizeof address) < 0) {
        int error = 0;
        socklen_t length = sizeof error;
        if(errno != EINPROGRESS || !wait_socket(fd, POLLOUT, deadline) ||
           getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &length) < 0 || error) goto failed;
    }
    unsigned char hello[8] = {0,'S','P',0,0,48,0,0}, reply[8];
    if(!transfer_socket(fd, hello, 8, 1, deadline) || !transfer_socket(fd, reply, 8, 0, deadline))
        goto failed;
    hello[5] = 49;
    if(memcmp(hello, reply, 8) != 0) goto failed;
    return fd;
failed:
    close(fd);
    return -1;
}

/* A correlated reply on the separate alive endpoint distinguishes a master
 * receive timeout from runtime loss. The reference ignores the reply body. */
static uint16_t discovered_alive_port;
static int32_t probe_runtime_alive(void) {
    const char *setting = getenv("SRANIPAL_LINUX_ALIVE_PORT");
    if(setting && (!*setting || strspn(setting, "0123456789") != strlen(setting))) return 1036;
    long port = setting ? strtol(setting, NULL, 10) : discovered_alive_port;
    if(port < 1 || port > 65535) return 1036;
    int64_t deadline = monotonic_ms()+1000;
    int fd = context_open((int)port, deadline);
    if(fd < 0) return 1036;
    unsigned char request[26];
    uint64_t length = htobe64(18);
    uint32_t tag = htonl(++transport_sequence | 0x80000000u);
    memcpy(request, &length, 8);
    memcpy(request+8, &tag, 4);
    memcpy(request+12, "Are you alive?", 14);
    int32_t status = 1036;
    if(!transfer_socket(fd, request, sizeof request, 1, deadline)) goto done;
    for(;;) {
        uint32_t reply_tag;
        if(!transfer_socket(fd, &length, 8, 0, deadline)) break;
        uint64_t size = be64toh(length);
        if(size < 4 || size > 27600000 || !transfer_socket(fd, &reply_tag, 4, 0, deadline)) break;
        size -= 4;
        unsigned char discard[1024];
        while(size) {
            size_t chunk = size < sizeof discard ? (size_t)size : sizeof discard;
            if(!transfer_socket(fd, discard, chunk, 0, deadline)) goto done;
            size -= chunk;
        }
        if(reply_tag == tag) { status = 1022; break; }
    }
done:
    close(fd);
    return status;
}

static int runtime_exchange(int fd, uint16_t command, uint16_t argument, uint16_t second, uint16_t third,
        int32_t *status, void *result, size_t result_size, int64_t deadline, const void *input, size_t input_size) {
    /* The original reserved field and unchanged version suffix let a newer
     * client offer a facial-only subset while old standalone hosts still
     * negotiate their full SRSNAP01 protocol. */
    static const char version[] = "0.1.0-linux;SRSNAP1";
    unsigned char request[46] = {0};
    *status = 1036;
    size_t size = 26;
    if(command == 1) {
        size += sizeof(version)-1;
        third = SNAPSHOT_FACIAL_OFFER;
    }
    if(command == 19) size += result_size;
    size += input_size;
    if(command == 21) size += 20;
    if(size > sizeof request) return 0;
    uint64_t length = htobe64(size - 8);
    uint32_t tag = htonl(++transport_sequence | 0x80000000u);
    uint32_t pid = (uint32_t)getpid();
    uint16_t seq = ++context_sequence;
    memcpy(request, &length, 8);
    memcpy(request+8, &tag, 4);
    memcpy(request+12, &pid, 4);
    memcpy(request+16, &seq, 2);
    memcpy(request+18, &command, 2);
    memcpy(request+20, &argument, 2);
    memcpy(request+22, &second, 2);
    memcpy(request+24, &third, 2);
    if(input) memcpy(request+26, input, input_size);
    if(command == 1) memcpy(request+26, version, sizeof(version)-1);
    if(!transfer_socket(fd, request, size, 1, deadline)) return 0;
    for(;;) {
        unsigned char reply[30];
        if(result_size > sizeof(reply)-10) return 0;
        if(!transfer_socket(fd, &length, 8, 0, deadline)) break;
        uint64_t received = be64toh(length);
        if(received < 10 || received > sizeof reply) return 0;
        if(!transfer_socket(fd, reply, (size_t)received, 0, deadline)) break;
        if(memcmp(reply, &tag, 4) || memcmp(reply+4, &seq, 2)) continue;
        int capabilities = 0;
        if(command == 1 && received == 18) {
            if(!memcmp(reply+10, "SRSNAP01", 8)) capabilities = SNAPSHOT_EYE | SNAPSHOT_LIP;
            else if(!memcmp(reply+10, "SRLIP001", 8))
                capabilities = SNAPSHOT_LIP | SNAPSHOT_INDEPENDENT_FACIAL | SNAPSHOT_EYE_PROBE_PENDING;
        }
        if(!capabilities && received != 10 + result_size) return 0;
        memcpy(status, reply+6, 4);
        if(command == 1) atomic_store(&snapshot_capabilities, *status == SR_WORK ? capabilities : 0);
        if(result_size) memcpy(result, reply+10, result_size);
        return 1;
    }
    if(errno == ETIMEDOUT) *status = probe_runtime_alive();
    return 0;
}

static int context_exchange(int fd, uint16_t command, int32_t *status, int64_t deadline) {
    return runtime_exchange(fd, command, 0, 0, 0, status, NULL, 0, deadline, NULL, 0);
}

static int module_reply_locked(uint16_t command, int32_t argument, int32_t second, int32_t third,
                               void *result, size_t size, const void *input, size_t input_size, int32_t *status) {
    *status = SR_NOT_INITIAL;
    if(context_fd < 0 || context_pid != getpid()) return 0;
    if(runtime_exchange(context_fd, command, (uint16_t)argument, (uint16_t)second, (uint16_t)third,
                        status, result, size, monotonic_ms()+1000, input, input_size)) return 1;
    drop_context_locked();
    return 0;
}

static int32_t module_io_locked(uint16_t command, int32_t argument, int32_t second, int32_t third,
                                void *result, size_t size, const void *input, size_t input_size) {
    int32_t status;
    module_reply_locked(command, argument, second, third, result, size, input, input_size, &status);
    return status;
}

static int32_t module_exchange_locked(uint16_t command, int32_t argument, int32_t second, int32_t third, void *result, size_t size) {
    return module_io_locked(command, argument, second, third, result, size, NULL, 0);
}

/* The negotiated host reads a single fresh SDK publication. Its successful
 * reply carries the original body including every optional section. The
 * connection mutex protects this shared receive buffer across all callers. */
#define SNAPSHOT_COMMAND 0x4c53
static unsigned char snapshot_body[sizeof(LipWire) + LIP_PREVIEW_SIZE];

/* Older face-capable hosts return INVALID_INPUT for an unknown snapshot
 * family. Probe that optional extension once per connection, only for eye
 * Initial. A full standalone acknowledgement needs no further negotiation. */
static void negotiate_eye_snapshots(void) {
    if(!supports_snapshot(SNAPSHOT_EYE_PROBE_PENDING)) return;
    pthread_mutex_lock(&context_mutex);
    if(context_fd >= 0 && context_pid == getpid() && supports_snapshot(SNAPSHOT_EYE_PROBE_PENDING)) {
        atomic_fetch_and(&snapshot_capabilities, ~SNAPSHOT_EYE_PROBE_PENDING);
        if(module_exchange_locked(SNAPSHOT_COMMAND, 0, 0, SNAPSHOT_EYE_PROBE, NULL, 0) == SR_WORK)
            atomic_fetch_or(&snapshot_capabilities, SNAPSHOT_EYE);
    }
    pthread_mutex_unlock(&context_mutex);
}

static int hosted_eye_identity(int *available) {
    if(!supports_snapshot(SNAPSHOT_EYE)) return 0;
    pthread_mutex_lock(&context_mutex);
    int handled = supports_snapshot(SNAPSHOT_EYE) && context_pid == getpid() && hosted_camera[2] >= 0;
    if(handled) {
        uint8_t ready = 0;
        int32_t status = module_exchange_locked(19, hosted_camera[2], 14, 0, &ready, sizeof ready);
        *available = status == SR_WORK && ready != 0;
    }
    pthread_mutex_unlock(&context_mutex);
    return handled;
}

static int32_t snapshot_exchange_locked(int type, size_t *body_size) {
    unsigned char request[26] = {0};
    uint64_t length = htobe64(sizeof request - 8);
    uint32_t tag = htonl(++transport_sequence | 0x80000000u), pid = (uint32_t)getpid();
    uint16_t sequence = ++context_sequence, command = SNAPSHOT_COMMAND;
    uint16_t camera = (uint16_t)hosted_camera[type], predictor = (uint16_t)hosted_prediction[type];
    uint16_t kind = (uint16_t)type;
    memcpy(request, &length, 8);
    memcpy(request+8, &tag, 4);
    memcpy(request+12, &pid, 4);
    memcpy(request+16, &sequence, 2);
    memcpy(request+18, &command, 2);
    memcpy(request+20, &camera, 2);
    memcpy(request+22, &predictor, 2);
    memcpy(request+24, &kind, 2);
    int64_t deadline = monotonic_ms()+1000;
    int32_t status = 1036;
    if(!transfer_socket(context_fd, request, sizeof request, 1, deadline)) goto failed;
    for(;;) {
        unsigned char header[10];
        if(!transfer_socket(context_fd, &length, 8, 0, deadline)) goto failed;
        uint64_t received = be64toh(length);
        if(received < sizeof header || received > sizeof header + sizeof snapshot_body) goto malformed;
        if(!transfer_socket(context_fd, header, sizeof header, 0, deadline)) goto failed;
        size_t n = (size_t)received - sizeof header;
        if(n && !transfer_socket(context_fd, snapshot_body, n, 0, deadline)) goto failed;
        if(memcmp(header, &tag, 4) || memcmp(header+4, &sequence, 2)) continue;
        memcpy(&status, header+6, 4);
        if(status && n) goto malformed;
        *body_size = n;
        return status;
    }
failed:
    if(errno == ETIMEDOUT) status = probe_runtime_alive();
    drop_context_locked();
    return status;
malformed:
    drop_context_locked();
    return SR_DATA_NOT_FOUND;
}

static int32_t extension_frame(int type, void *frame, size_t base, void *lip_image,
                               EyeAux *eye_aux, int *camera_only, int *result) {
    /* A frame-only facial producer keeps delivering during a concurrent eye
     * activation, whose registration handshake may hold context_mutex. */
    if(type == 3 && (!supports_snapshot(SNAPSHOT_LIP) || !atomic_load(&hosted_module_seen[3]))) {
        if(!atomic_load(&lip_initialized)) return SR_NOT_INITIAL;
        *result = read_frame_full(3, frame, base, NULL, lip_image, NULL, 0);
        return *result ? SR_WORK : SR_DATA_NOT_FOUND;
    }
    pthread_mutex_lock(&context_mutex);
    if(!atomic_load(initialized_modules[type])) {
        pthread_mutex_unlock(&context_mutex);
        return SR_NOT_INITIAL;
    }
    if(type == 2) {
        refresh_eye_layout_locked(type);
        if(!atomic_load(initialized_modules[type])) {
            pthread_mutex_unlock(&context_mutex);
            return SR_NOT_INITIAL;
        }
    }
    if(camera_only) *camera_only = hosted_camera[type] >= 0 && (hosted_prediction[type] < 0 || wearable_layout[type]);
    if(!supports_snapshot(type == 3 ? SNAPSHOT_LIP : SNAPSHOT_EYE) || !hosted_module_seen[type]) {
        pthread_mutex_unlock(&context_mutex);
        *result = read_frame_full((uint32_t)type, frame, base, NULL, lip_image, eye_aux, 0);
        return *result ? SR_WORK : SR_DATA_NOT_FOUND;
    }
    size_t n = 0;
    int32_t status = SR_NOT_INITIAL;
    if(context_fd < 0 || context_pid != getpid()) goto done;
    status = snapshot_exchange_locked(type, &n);
    if(status != SR_WORK) goto done;
    status = SR_DATA_NOT_FOUND;
    if(n < base) goto done;
    memcpy(frame, snapshot_body, base); /* SDK frame is private staging. */
    if(!valid_frame((uint32_t)type,frame)) goto done;
    size_t extra = n-base;
    int layout = FRAME_READ_OK;
    if(type==2 && extra==sizeof(SRVerbose)) {
        if(memcmp(snapshot_body+base, &((SREyeDataV2 *)frame)->verbose, extra)) goto done;
        memcpy(&eye_aux->verbose, snapshot_body+base, extra);
        layout = FRAME_READ_MEASUREMENTS;
    } else if(type==2 && (extra==sizeof(EyeAux) || extra==sizeof(EyeAux)+30*sizeof(float))) {
        memcpy(eye_aux, snapshot_body+base, sizeof *eye_aux);
        if(!valid_eye_aux(eye_aux)) goto done;
        layout = FRAME_READ_WITH_PREVIEW;
    } else if(type==3 && extra==LIP_PREVIEW_SIZE) {
        memcpy(lip_image, snapshot_body+base, extra);
        layout = FRAME_READ_WITH_PREVIEW;
    } else if(extra) goto done;
    *result = layout;
    status = SR_WORK;
done:
    pthread_mutex_unlock(&context_mutex);
    return status;
}

/* GetMultiData uses a variable descriptor array and payload. Keep it separate
 * from the bounded scalar exchange, and validate every field before copying
 * any caller bytes. The largest supported output is a 320000-byte lip image. */
static int32_t module_data_locked(int32_t module, const uint16_t *fields,
                                 void *const *outputs, const size_t *sizes, size_t count) {
    if(context_fd < 0 || context_pid != getpid()) return SR_NOT_INITIAL;
    if(!count || count > 4) return SR_INVALID_INPUT;
    size_t expected = 10 + count * 24;
    for(size_t i = 0; i < count; ++i) {
        if(!outputs[i] || sizes[i] > 320000 || expected > 321024 - sizes[i]) return SR_INVALID_INPUT;
        expected += sizes[i];
    }
    unsigned char request[26 + 4*24] = {0};
    size_t request_size = 26 + count*24;
    uint64_t length = htobe64(request_size - 8);
    uint32_t tag = htonl(++transport_sequence | 0x80000000u);
    uint32_t pid = (uint32_t)getpid();
    uint16_t sequence = ++context_sequence, command = 17, id = (uint16_t)module, n = (uint16_t)count;
    memcpy(request, &length, 8);
    memcpy(request+8, &tag, 4);
    memcpy(request+12, &pid, 4);
    memcpy(request+16, &sequence, 2);
    memcpy(request+18, &command, 2);
    memcpy(request+20, &id, 2);
    memcpy(request+22, &n, 2);
    for(size_t i = 0; i < count; ++i) memcpy(request+28+i*24, &fields[i], 2);
    unsigned char *reply = malloc(expected);
    if(!reply) return SR_DATA_NOT_FOUND;
    int32_t status = 1036;
    int64_t deadline = monotonic_ms()+1000;
    if(!transfer_socket(context_fd, request, request_size, 1, deadline)) goto failed;
    for(;;) {
        if(!transfer_socket(context_fd, &length, 8, 0, deadline)) goto failed;
        uint64_t received = be64toh(length);
        if(received < 10 || received > expected) goto malformed;
        if(!transfer_socket(context_fd, reply, (size_t)received, 0, deadline)) goto failed;
        if(memcmp(reply, &tag, 4) || memcmp(reply+4, &sequence, 2)) continue;
        memcpy(&status, reply+6, 4);
        if(status) break;
        if(received != expected) goto malformed;
        for(size_t i = 0; i < count; ++i) {
            uint16_t field;
            uint64_t size;
            memcpy(&field, reply+12+i*24, 2);
            memcpy(&size, reply+18+i*24, 8);
            if(field != fields[i] || size != sizes[i]) goto malformed;
        }
        size_t offset = 10 + count*24;
        for(size_t i = 0; i < count; ++i) {
            memcpy(outputs[i], reply+offset, sizes[i]);
            offset += sizes[i];
        }
        break;
    }
    free(reply);
    return status;
failed:
    if(errno == ETIMEDOUT) status = probe_runtime_alive();
    goto retire;
malformed:
    status = SR_DATA_NOT_FOUND;
retire:
    free(reply);
    drop_context_locked();
    return status;
}

static int hosted_eye_data(int type, void *data, void *image, float *values, int32_t *status) {
    pthread_mutex_lock(&context_mutex);
    int handled = 1;
    if(!atomic_load(initialized_modules[type])) { *status = SR_NOT_INITIAL; goto done; }
    if(!hosted_module_seen[type]) { handled = 0; goto done; }
    refresh_eye_layout_locked(type);
    unsigned char *frame = data;
    const uint16_t camera_field[] = {3};
    void *camera_output[] = {frame + 16};
    const size_t camera_size[] = {sizeof(SRVerbose)};
    *status = module_data_locked(sdk_camera[0], camera_field, camera_output, camera_size, 1);
    if(*status) goto done;
    if(!image && (wearable_only_prediction[type] || wearable_layout[type] || headset_identity() == 0)) {
        const uint16_t fields[] = {1,2};
        void *outputs[] = {frame+4,frame+8};
        const size_t sizes[] = {4,4};
        *status = module_data_locked(sdk_camera[0], fields, outputs, sizes, 2);
        goto done;
    }
    /* The image getter always requests the legacy predictor. A missing
     * wearable-only predictor is an explicit Linux capability limitation. */
    if(image && (wearable_only_prediction[type] || wearable_layout[type])) { *status = SR_DATA_NOT_FOUND; goto done; }
    float predicted[30];
    const uint16_t fields[] = {2,3,0,1};
    void *outputs[] = {frame+4,frame+8,predicted,image};
    const size_t sizes[] = {4,4,type == 2 ? 120 : 24,20000};
    *status = module_data_locked(sdk_prediction[type], fields, outputs, sizes, image ? 4 : 3);
    if(*status) goto done;
    frame[0] = predicted[0] > 0;
    if(image) {
        memcpy(values, predicted, 24);
    } else {
        memcpy(frame+offsetof(SREyeData,verbose.left.openness), predicted+2, 4);
        memcpy(frame+offsetof(SREyeData,verbose.right.openness), predicted+3, 4);
        if(type == 2) {
            for(size_t i = 0; i < 3; ++i) {
                memcpy(frame+offsetof(SREyeDataV2,left_expression)+i*4, predicted+4+i*2, 4);
                memcpy(frame+offsetof(SREyeDataV2,right_expression)+i*4, predicted+5+i*2, 4);
            }
        }
    }
done:
    pthread_mutex_unlock(&context_mutex);
    return handled;
}

static int hosted_lip_data(int type, void *data, void *image, int32_t *status) {
    pthread_mutex_lock(&context_mutex);
    int handled = 1;
    if(!atomic_load(initialized_modules[type])) { *status = SR_NOT_INITIAL; goto done; }
    if(!hosted_module_seen[type]) { handled = 0; goto done; }
    const uint16_t fields[] = {2,3,0,1};
    unsigned char *frame = data;
    void *outputs[] = {frame,frame+4,frame+16,image};
    const size_t sizes[] = {4,4,type == 3 ? 240 : 108,320000};
    *status = module_data_locked(sdk_prediction[type], fields, outputs, sizes, image ? 4 : 3);
done:
    pthread_mutex_unlock(&context_mutex);
    return handled;
}

int32_t SRanipal_GetSystemTime(int64_t *value) {
    if(!value) return SR_NULL_POINTER;
    pthread_mutex_lock(&context_mutex);
    if(context_fd >= 0) {
        int32_t words[2], status;
        if(module_reply_locked(19, sdk_camera[0], 16, 4, words, sizeof words, NULL, 0, &status)) {
            /* The SDK sign-extends each word before combining them, including on module errors. */
            uint64_t bits = ((uint64_t)(int64_t)words[1] << 20) | (uint64_t)(int64_t)words[0];
            memcpy(value, &bits, sizeof bits);
        }
        pthread_mutex_unlock(&context_mutex);
        return status;
    }
    pthread_mutex_unlock(&context_mutex);
    if(!atomic_load(&eye_initialized) && !atomic_load(&eye_v1_initialized)) {
        *value = 0;
        return SR_NOT_INITIAL;
    }
    struct timespec now;
    if(clock_gettime(CLOCK_MONOTONIC,&now)!=0) return SR_DATA_NOT_FOUND;
    uint64_t micros=(uint64_t)now.tv_sec*1000000ULL+(uint64_t)now.tv_nsec/1000ULL;
    *value=(int64_t)(micros&((1ULL<<40)-1));
    return SR_WORK;
}
static int32_t module_exchange(uint16_t command, int32_t argument, int32_t second, int32_t third, void *result, size_t size) {
    pthread_mutex_lock(&context_mutex);
    int32_t status = module_exchange_locked(command, argument, second, third, result, size);
    pthread_mutex_unlock(&context_mutex);
    return status;
}

/* SDK selector 4 controls parameter zero on FacialDriverModule (type 13). */
static int32_t change_facial_driver(int enable) {
    pthread_mutex_lock(&context_mutex);
    int32_t status = SR_WORK;
    int32_t id = facial_driver_id;
    uint8_t value = enable != 0;
    if(enable && id < 0) {
        status = module_exchange_locked(10, 13, 0, 0, &id, sizeof id);
        if(status) goto done;
        if(id < 0 || id > INT16_MAX) {
            status = SR_INVALID_INPUT;
            drop_context_locked();
            goto done;
        }
        status = module_exchange_locked(11, id, 0, 0, NULL, 0);
        if(status == SR_WORK || status == SR_INVALID_CHANGE)
            status = module_io_locked(20, id, 0, 0, NULL, 0, &value, sizeof value);
        if(!status) facial_driver_id = id;
        else if(context_fd >= 0) {
            for(int command = 13; command <= 15; ++command) {
                if(module_exchange_locked(command, id, 0, 0, NULL, 0)) {
                    drop_context_locked();
                    break;
                }
            }
        }
    } else if(!enable && id >= 0) {
        status = module_io_locked(20, id, 0, 0, NULL, 0, &value, sizeof value);
        if(!status) {
            facial_driver_id = -1;
            if(!atomic_load(&eye_initialized) && !atomic_load(&eye_v1_initialized) &&
               !atomic_load(&lip_initialized) && !atomic_load(&lip_v1_initialized))
                atomic_store(&registered_context_ready, 0);
        }
    }
done:
    pthread_mutex_unlock(&context_mutex);
    return status;
}

static int32_t start_host_modules(int type) {
    pthread_mutex_lock(&context_mutex);
    int32_t status;
    static const int predictions[] = {12, 10, 14, 15};
    int family = type & 1;
    int prediction_enabled = family || headset_identity() != 0;
    if(!family) {
        callback_prediction_enabled = prediction_enabled;
        wearable_layout[type] = 0;
        next_layout_check[type] = 0;
    }
    int clear_prediction = 1;
    hosted_module_seen[type] = 1;
    /* Repeated Initial is not a no-op. Create retrieves the process-shared
     * module handles, and the complete startup sequence runs again. */
    status = module_exchange_locked(10, family ? 9 : 11, 0, 0,
                                    &sdk_camera[family], sizeof sdk_camera[family]);
    if(context_fd < 0) goto done;
    hosted_camera[family] = hosted_camera[family + 2] = sdk_camera[family];
    if(status) goto rollback;
    if(sdk_camera[family] < 0 || sdk_camera[family] > INT16_MAX) {
        status = SR_INVALID_INPUT;
        goto failed;
    }
    if(!family) {
        uint8_t available = 0;
        status = module_exchange_locked(19, sdk_camera[family], 14, 0, &available, sizeof available);
        if(context_fd < 0) goto done;
        /* The original ignores the query return code and tests its output
         * byte. A false byte cleans only the camera, preserving predictor ID. */
        if(!available) { status = 1038; clear_prediction = 0; goto rollback; }
    }
    if(prediction_enabled) {
        wearable_only_prediction[type] = 0;
        status = module_exchange_locked(10, predictions[type], 0, 0,
                                        &sdk_prediction[type], sizeof sdk_prediction[type]);
        if(context_fd < 0) goto done;
        hosted_prediction[type] = sdk_prediction[type];
        if(!family && status == SR_NOT_SUPPORTED) {
            /* Explicit Linux extension: a wearable-only host supplies camera
             * measurements without an image predictor. */
            sdk_prediction[type] = hosted_prediction[type] = -1;
            wearable_only_prediction[type] = 1;
            prediction_enabled = 0;
        } else if(status) goto rollback;
        else if(sdk_prediction[type] < 0 || sdk_prediction[type] > INT16_MAX) {
            status = SR_INVALID_INPUT;
            goto failed;
        }
    } else {
        hosted_prediction[type] = -1;
    }
    for(int command = 11; command <= 12; ++command) {
        const int32_t ids[] = {sdk_camera[family], sdk_prediction[type]};
        for(int i = 0; i < (prediction_enabled ? 2 : 1); ++i) {
            status = module_exchange_locked(command, ids[i], 0, 0, NULL, 0);
            if(context_fd < 0) goto done;
            /* All four reference startup paths accept INVALID_CHANGE on initialize. */
            if(status != SR_WORK && !(command == 11 && status == SR_INVALID_CHANGE)) goto rollback;
        }
    }
    if(prediction_enabled) {
        status = module_exchange_locked(16, sdk_camera[family], sdk_prediction[type], 1, NULL, 0);
        if(context_fd < 0) goto done;
        if(status) goto rollback;
    }
    status = SR_WORK;
    atomic_store(initialized_modules[type], 1);
    goto done;
rollback:
    /* Source rollback is camera then predictor, each Stop→Release→Destroy.
     * A confirmed cleanup error short-circuits only that handle. It does not
     * replace the startup error or clear an earlier initialized flag. */
    for(int i = 0; i < (clear_prediction && prediction_enabled ? 2 : 1); ++i) {
        int32_t id = i ? sdk_prediction[type] : sdk_camera[family];
        for(int command = 13; command <= 15; ++command) {
            int32_t cleanup = module_exchange_locked(command, id, 0, 0, NULL, 0);
            if(context_fd < 0) goto done;
            if(cleanup) break;
        }
        if(i) sdk_prediction[type] = hosted_prediction[type] = -1;
        else sdk_camera[family] = hosted_camera[family] = hosted_camera[family + 2] = -1;
    }
    /* On a non-Pro-Eye headset the SDK still clears the skipped prediction
     * global on ordinary startup failure, but sends no prediction cleanup. */
    if(clear_prediction) sdk_prediction[type] = hosted_prediction[type] = -1;
    goto done;
failed:
    /* Invalid wire handles cannot safely be used in later module requests. */
    drop_context_locked();
done:
    pthread_mutex_unlock(&context_mutex);
    return status;
}

static int32_t release_host_modules(int type) {
    pthread_mutex_lock(&context_mutex);
    if(type == 0 || type == 2) release_eye_callbacks_locked(type == 2);
    if(context_fd >= 0) {
        int prediction_enabled = (type & 1) || headset_identity() != 0;
        /* The Linux wearable-only extension has no predictor to stop. */
        if(!(type & 1) && wearable_only_prediction[type]) prediction_enabled = 0;
        module_exchange_locked(13, sdk_camera[type & 1], 0, 0, NULL, 0);
        if(context_fd >= 0 && prediction_enabled)
            module_exchange_locked(13, sdk_prediction[type], 0, 0, NULL, 0);
    }
    /* Both confirmed Stop errors are ignored by the reference Release.
     * Transport loss has independently invalidated the hosted context above. */
    atomic_store(initialized_modules[type], 0);
    if(!atomic_load(&eye_initialized) && !atomic_load(&eye_v1_initialized) &&
       !atomic_load(&lip_initialized) && !atomic_load(&lip_v1_initialized) && facial_driver_id < 0)
        atomic_store(&registered_context_ready, 0);
    pthread_mutex_unlock(&context_mutex);
    return SR_WORK;
}

static int host_module_status(int family, int32_t *value, int32_t *error) {
    if(!atomic_load(&registered_context_ready)) return 0;
    pthread_mutex_lock(&context_mutex);
    /* The reference queries handle zero for every selector except 0 and 1.
     * Keep the standalone frame-reader extension's validation separate. */
    int32_t module = 0;
    if(family == 0 || family == 1) {
        module = family == 0 ? sdk_camera[0] : sdk_prediction[1];
    }
    {
        unsigned char info[20] = {0};
        *error = module_exchange_locked(21, module, 0, 0, info, sizeof info);
        int16_t state;
        memcpy(&state, info+4, sizeof state);
        *value = state == 2 ? SR_STATUS_WORKING :
                 (state == 1 || state == 3) ? SR_STATUS_IDLE : SR_STATUS_ERROR;
    }
    pthread_mutex_unlock(&context_mutex);
    return 1;
}

int32_t SRanipalLinux_CreateModule(int32_t type, int32_t *id) {
    if(!id) return SR_NULL_POINTER;
    return module_exchange(10, type, 0, 0, id, sizeof *id);
}

int32_t SRanipalLinux_ModuleCommand(int32_t command, int32_t id) {
    if(command < 11 || command > 15) return SR_INVALID_INPUT;
    return module_exchange((uint16_t)command, id, 0, 0, NULL, 0);
}

static int32_t set_eye_prediction_bypass(int type, uint8_t enabled) {
    if(enabled > 1) return SR_INVALID_INPUT;
    pthread_mutex_lock(&context_mutex);
    int32_t status = SR_NOT_INITIAL;
    if(hosted_prediction[type] >= 0)
        status = module_io_locked(20,hosted_prediction[type],0,0,NULL,0,&enabled,sizeof enabled);
    pthread_mutex_unlock(&context_mutex);
    return status;
}

int32_t SRanipalLinux_SetLegacyEyePredictionBypass(uint8_t enabled) {
    return set_eye_prediction_bypass(0,enabled);
}

int32_t SRanipalLinux_SetEyePredictionBypass_v2(uint8_t enabled) {
    return set_eye_prediction_bypass(2,enabled);
}

int32_t SRanipalLinux_LinkModules(int32_t source, int32_t destination, int32_t mode) {
    return module_exchange(16, source, destination, mode, NULL, 0);
}

int32_t SRanipalLinux_GetModuleInfo(int32_t id, unsigned char record[20]) {
    if(!record) return SR_NULL_POINTER;
    return module_exchange(21, id, 0, 0, record, 20);
}

static const char bundled_presenter[] = "sranipal-linux-calibrate-vr";

/* A PATH script with a missing interpreter also gives posix_spawnp ENOENT.
 * Keep that failure with the user's selected program. */
static int tool_exists_on_path(const char *name) {
    const char *path = getenv("PATH");
    char *copy = strdup(path ? path : _PATH_DEFPATH);
    if(!copy) return 1;
    char *next = copy;
    char *dir;
    int found = 0;
    while((dir = strsep(&next, ":")) != NULL) {
        char candidate[PATH_MAX];
        int len = snprintf(candidate, sizeof candidate, "%s/%s", *dir ? dir : ".", name);
        struct stat st;
        if(len > 0 && (size_t)len < sizeof candidate && lstat(candidate, &st) == 0) {
            found = 1;
            break;
        }
    }
    free(copy);
    return found;
}

static int loaded_sdk_path(char path[PATH_MAX]) {
    Dl_info info;
    /* Use this DSO's own address. Relative loader names cannot safely be
     * resolved against a client that may have changed working directory. */
    return dladdr(bundled_presenter, &info) && info.dli_fname && info.dli_fname[0] == '/' &&
           realpath(info.dli_fname, path) != NULL;
}

static int sdk_relative_tool(const char *name, char path[PATH_MAX]) {
    char origin[PATH_MAX];
    if(!loaded_sdk_path(origin)) return 0;
    *strrchr(origin, '/') = '\0';
    char *leaf = strrchr(origin, '/');
    if(!leaf) return 0;

    const char *bin;
    if(!strcmp(leaf, "/lib") || !strcmp(leaf, "/lib64")) {
        *leaf = '\0';
        bin = "bin";
    } else {
        static const char build_suffix[] = "/build/native";
        size_t len = strlen(origin);
        size_t suffix_len = sizeof build_suffix - 1;
        if(len < suffix_len || strcmp(origin + len - suffix_len, build_suffix)) return 0;
        origin[len - suffix_len] = '\0';
        int n = snprintf(path, PATH_MAX, "%s/src/sranipal_linux/calibration_vr_client.py", origin);
        struct stat st;
        if(n < 0 || n >= PATH_MAX || stat(path, &st) != 0 || !S_ISREG(st.st_mode)) return 0;
        bin = ".venv/bin";
    }
    int n = snprintf(path, PATH_MAX, "%s/%s/%s", origin, bin, name);
    return n > 0 && n < PATH_MAX;
}

static int spawn_bundled_tool(pid_t *child, char **argv, const posix_spawn_file_actions_t *actions) {
    extern char **environ;
    int result = posix_spawnp(child, argv[0], actions, NULL, argv, environ);
    if((result == ENOENT || result == ENOTDIR) && !tool_exists_on_path(argv[0])) {
        char path[PATH_MAX];
        if(sdk_relative_tool(argv[0], path)) {
            char *name = argv[0];
            argv[0] = path;
            result = posix_spawn(child, path, actions, NULL, argv, environ);
            argv[0] = name;
        }
    }
    return result;
}

static void request_eye_agreement(void) {
    char sdk_path[PATH_MAX];
    char *args[] = {"sranipal-linux-dashboard", "--eye-agreement", NULL, NULL, NULL};
    if(!getenv("SRANIPAL_LINUX_SDK_LIBRARY") && loaded_sdk_path(sdk_path)) {
        args[2] = "--sdk-library";
        args[3] = sdk_path;
    }
    pid_t child;
    if(spawn_bundled_tool(&child, args, NULL) == 0) {
        /* Initial checks the saved election again after the helper exits. */
        while(waitpid(child, NULL, 0) < 0 && errno == EINTR) {}
    }
}

static int32_t launch_calibration_presenter(const char *program) {
    char result_arg[48];
    char *bundled_args[] = {(char *)bundled_presenter, "--from-sdk", result_arg, NULL};
    char *custom_args[] = {(char *)program, NULL};
    posix_spawn_file_actions_t actions;
    int fd = -1;
    if(!program) {
        /* An anonymous per-launch result carries signed SDK errors wider than
         * a process exit status. Only the selected child inherits this fd. */
        fd = memfd_create("sranipal-calibration-result", MFD_CLOEXEC);
        if(fd < 0) return 1031;
        if(fd < 3) {
            int moved = fcntl(fd, F_DUPFD_CLOEXEC, 3);
            close(fd);
            if(moved < 0) return 1031;
            fd = moved;
        }
        snprintf(result_arg, sizeof result_arg, "--sdk-result-fd=%d", fd);
        if(posix_spawn_file_actions_init(&actions) != 0) { close(fd); return 1031; }
        if(posix_spawn_file_actions_adddup2(&actions, fd, fd) != 0) {
            posix_spawn_file_actions_destroy(&actions); close(fd); return 1031;
        }
    }
    extern char **environ;
    pid_t child;
    int spawned = program ? posix_spawnp(&child, program, NULL, NULL, custom_args, environ)
                          : spawn_bundled_tool(&child, bundled_args, &actions);
    if(!program) posix_spawn_file_actions_destroy(&actions);
    int32_t result = 1031;
    if(spawned == 0) {
        int status;
        pid_t waited;
        do { waited = waitpid(child, &status, 0); } while(waited < 0 && errno == EINTR);
        result = waited == child && WIFEXITED(status) ? WEXITSTATUS(status) : 1;
        if(fd >= 0 && waited == child && WIFEXITED(status)) {
            int32_t full;
            ssize_t count;
            do { count = pread(fd, &full, sizeof full, 0); } while(count < 0 && errno == EINTR);
            if(count == sizeof full && (uint8_t)full == result) result = full;
            else if(result == 0) result = 1;
        }
    }
    if(fd >= 0) close(fd);
    return result;
}

int32_t LaunchEyeCalibration(void *callback) {
    (void)callback; /* The inspected SDK does not consume this argument. */
    if(eye_tracking_disabled()) return SR_EYE_TRACKING_DISABLED;

    const char *dir = getenv("XDG_RUNTIME_DIR");
    char lock_path[4096];
    int n = snprintf(lock_path, sizeof lock_path, "%s/sranipal-calibration-%lu.lock",
                     dir && *dir ? dir : "/tmp", (unsigned long)getuid());
    if(n < 0 || (size_t)n >= sizeof lock_path) return 1031;
    int lock = open(lock_path, O_RDWR | O_CREAT | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK, 0600);
    if(lock < 0) return 1031;
    int result = 1031;
    struct stat st;
    if(fstat(lock, &st) < 0 || !S_ISREG(st.st_mode) || st.st_uid != getuid()) goto done;
    if(flock(lock, LOCK_EX | LOCK_NB) < 0) {
        if(errno == EWOULDBLOCK) result = 2001;
        goto done;
    }

    result = launch_calibration_presenter(getenv("SRANIPAL_LINUX_CALIBRATION_PROGRAM"));
done:
    close(lock);
    return result;
}

/* systemd owns the service lifetime and coalesces simultaneous start jobs.
 * The SDK waits for the launcher's existing ready-port announcement. */
static int fresh_lip_frame(int type) {
    if(type == 1) {
        LipWireV1 frame;
        return read_frame(4, &frame, sizeof frame);
    }
    LipWire frame;
    return read_frame(3, &frame, sizeof frame);
}

static int32_t activate_user_runtime(const char *profile, RuntimePorts *ports, int lip_type) {
    const char *unit;
    if(!strcmp(profile, "eye")) unit = "sranipal-linux-eye.service";
    else if(!strcmp(profile, "lip")) unit = "sranipal-linux-lip.service";
    else return -3;
    char *argv[] = {"systemctl", "--user", "--no-block", "--no-ask-password", "start", (char *)unit, NULL};
    extern char **environ;
    const char *record = !strcmp(profile, "eye") ? "eye.ports" : "lip.ports";
    *ports = discover_runtime_ports(record);
    pid_t child = -1;
    int pending = !ports->master;
    if(pending && posix_spawnp(&child, argv[0], NULL, NULL, argv, environ) != 0) return 1036;
    int64_t deadline = monotonic_ms() + 10000;
    while(monotonic_ms() < deadline) {
        if(pending) {
            int status;
            pid_t result = waitpid(child, &status, WNOHANG);
            if(result < 0 && errno != EINTR) return 1036;
            if(result == child) {
                if(!WIFEXITED(status) || WEXITSTATUS(status) != 0) return 1036;
                pending = 0;
            }
        }
        if(!pending) {
            *ports = discover_runtime_ports(record);
            if(ports->master && (lip_type < 0 || fresh_lip_frame(lip_type))) return SR_WORK;
        }
        struct timespec delay = {.tv_nsec = 25000000};
        nanosleep(&delay, NULL);
    }
    if(pending) {
        kill(child, SIGKILL);
        while(waitpid(child, NULL, 0) < 0 && errno == EINTR) {}
    }
    return 1036;
}

static int32_t ensure_combined_face_producer(int type) {
    RuntimePorts ports;
    /* An independently running frame producer is also usable by the eye host. */
    return fresh_lip_frame(type) ? SR_WORK : activate_user_runtime("lip", &ports, type);
}

static int32_t ensure_runtime_connection(int module_initialization) {
    int32_t status = 1036;
    pthread_mutex_lock(&context_mutex);
    if(context_fd >= 0) {
        if(context_peer_idle_locked()) {
            if(module_initialization || atomic_load(&registered_context_ready)) {
                atomic_store(&registered_context_ready, 1);
                status = SR_WORK;
                goto done;
            }
            /* Release of the last module cleared the SDK flag. An explicit
             * CreateRuntimeConnection issues create again on this live peer. */
            if(context_exchange(context_fd, 1, &status, monotonic_ms()+1000)) {
                atomic_store(&registered_context_ready, status == SR_WORK);
                goto done;
            }
            drop_context_locked();
            goto done;
        }
        drop_context_locked();
    }
    atomic_store(&registered_context_ready, 0);
    const char *setting = getenv("SRANIPAL_LINUX_MASTER_PORT");
    if(setting && (!*setting || strspn(setting, "0123456789") != strlen(setting))) {
        status = -3;
        goto done;
    }
    const char *autostart = getenv("SRANIPAL_LINUX_AUTOSTART");
    int combined = autostart && !strcmp(autostart, "both");
    RuntimePorts ports = {0};
    const char *ini = getenv("SRANIPAL_LINUX_RUNTIME_CONFIG");
    if(!setting && ini) {
        if(!read_runtime_ports(ini, &ports.master, &ports.alive)) {
            status = -3;
            goto done;
        }
    } else if(!setting && autostart) {
        /* Activation checks the selected family's live announcement before
         * starting its unit. A different family can remain online throughout. */
        status = activate_user_runtime(combined ? "eye" : autostart, &ports, -1);
        if(status != SR_WORK) goto done;
        status = 1036;
    } else if(!setting) {
        ports = discover_runtime_ports(NULL);
    }
    long port = setting ? strtol(setting, NULL, 10) : ports.master;
    discovered_alive_port = setting ? 0 : ports.alive;
    if(port < 1 || port > 65535) { status = -3; goto done; }
    int64_t deadline = monotonic_ms() + 1000;
    int fd = context_open((int)port, deadline);
    if(fd >= 0) {
        if(context_exchange(fd, 1, &status, deadline) && status == SR_WORK) {
            context_fd = fd;
            context_pid = getpid();
            atomic_store(&registered_context_ready, 1);
        } else {
            close(fd);
        }
    }
done:
    pthread_mutex_unlock(&context_mutex);
    return status;
}

int32_t CreateRuntimeConnection(void) {
    return ensure_runtime_connection(0);
}

int32_t SRanipalLinux_DestroyRuntimeConnection(void) {
    int32_t status = SR_WORK;
    pthread_mutex_lock(&context_mutex);
    if(context_fd >= 0) {
        if(context_pid == getpid()) context_exchange(context_fd, 2, &status, monotonic_ms()+1000);
        drop_context_locked();
    }
    atomic_store(&registered_context_ready, 0);
    pthread_mutex_unlock(&context_mutex);
    wait_for_retired_callbacks(0);
    wait_for_retired_callbacks(1);
    return status;
}

static int32_t eye_local_request(const char *name,uint32_t operation,double value,double *result) {
    const char *dir=getenv("SRANIPAL_LINUX_FRAME_DIR"),*runtime=getenv("XDG_RUNTIME_DIR");
    struct sockaddr_un addr={.sun_family=AF_UNIX};
    int n=dir?snprintf(addr.sun_path,sizeof addr.sun_path,"%s/%s",dir,name)
        :runtime?snprintf(addr.sun_path,sizeof addr.sun_path,"%s/sranipal-linux/%s",runtime,name):-1;
    if(n<0 || (size_t)n>=sizeof addr.sun_path) return SR_DATA_NOT_FOUND;
    int fd=socket(AF_UNIX,SOCK_STREAM|SOCK_CLOEXEC|SOCK_NONBLOCK,0);
    if(fd<0) return SR_DATA_NOT_FOUND;
    int32_t status=SR_DATA_NOT_FOUND;int64_t now=monotonic_ms(),deadline=now+500;
    if(now<0) goto done;
    int connected=connect(fd,(struct sockaddr*)&addr,sizeof addr);
    if(connected<0) {
        if(errno!=EINPROGRESS || !wait_socket(fd,POLLOUT,deadline)) goto done;
        int error=0;socklen_t size=sizeof error;
        if(getsockopt(fd,SOL_SOCKET,SO_ERROR,&error,&size)!=0 || error) goto done;
    }
    struct ucred peer;socklen_t peer_size=sizeof peer;
    if(getsockopt(fd,SOL_SOCKET,SO_PEERCRED,&peer,&peer_size)!=0 || peer.uid!=getuid()) goto done;
    unsigned char request[20],reply[12];
    memcpy(request,"SRPARAM1",8);memcpy(request+8,&operation,4);memcpy(request+12,&value,8);
    if(!transfer_socket(fd,request,sizeof request,1,deadline) || !transfer_socket(fd,reply,sizeof reply,0,deadline)) goto done;
    memcpy(&status,reply,4);
    if(status==SR_WORK) {
        double received;memcpy(&received,reply+4,8);
        if(received<0 || received>1 || (operation!=1 && operation!=2 && !isfinite(received))) status=SR_DATA_NOT_FOUND;
        else if(result) *result=received;
    } else if(status!=SR_INVALID_INPUT && status!=SR_DATA_NOT_FOUND && !(operation==4 && status==-1))
        status=SR_DATA_NOT_FOUND;
done:
    close(fd);return status;
}
static int32_t eye_parameter_request(uint32_t operation,double value,double *result) {
    return eye_local_request("eye-parameters.sock",operation,value,result);
}
/* A completed exchange succeeds. Exhausting the configured attempts returns -1. */
int32_t SRanipal_UpdateTimeSync(void) {
    pthread_mutex_lock(&context_mutex);
    if(context_fd >= 0) {
        const uint8_t update = 1;
        int32_t status = module_io_locked(20, sdk_camera[0], 15, 0, NULL, 0, &update, sizeof update);
        pthread_mutex_unlock(&context_mutex);
        return status;
    }
    pthread_mutex_unlock(&context_mutex);
    if(!atomic_load(&eye_initialized) && !atomic_load(&eye_v1_initialized)) return SR_NOT_INITIAL;
    return eye_local_request("eye-timesync.sock",4,0,NULL);
}
static int32_t gaze_parameter(double *output, const double *input) {
    pthread_mutex_lock(&context_mutex);
    if(context_fd >= 0) {
        /* These SDK exports delegate to the client using the stored camera
         * ID even before eye Initial or after Release. A complete reply owns
         * its typed output independently of its module status. */
        int32_t status = (!input && !output) ? SR_NULL_POINTER :
            module_io_locked(input ? 20 : 19, sdk_camera[0], 2, 3,
                             output, input ? 0 : sizeof *output, input, input ? sizeof *input : 0);
        pthread_mutex_unlock(&context_mutex);
        return status;
    }
    pthread_mutex_unlock(&context_mutex);
    if(!atomic_load(&eye_initialized) && !atomic_load(&eye_v1_initialized)) return SR_NOT_INITIAL;
    if(!input && !output) return SR_NULL_POINTER;
    if(input && (*input < 0 || *input > 1)) return SR_INVALID_INPUT;
    return eye_parameter_request(input ? 2 : 1, input ? *input : 0, output);
}

int32_t GetEyeParameter(SREyeParameter *value) {
    if(eye_tracking_disabled()) return SR_EYE_TRACKING_DISABLED;
    return gaze_parameter(value ? &value->sensitive_factor : NULL, NULL);
}
int32_t SetEyeParameter(SREyeParameter value) {
    if(eye_tracking_disabled()) return SR_EYE_TRACKING_DISABLED;
    return gaze_parameter(NULL, &value.sensitive_factor);
}
int32_t IsUserNeedCalibration(uint8_t *needed) {
    if(eye_tracking_disabled()) return SR_EYE_TRACKING_DISABLED;
    pthread_mutex_lock(&context_mutex);
    if(context_fd >= 0) {
        int32_t status = needed ? module_exchange_locked(19, sdk_camera[0], 13, 0, needed, sizeof *needed)
                                : SR_NULL_POINTER;
        pthread_mutex_unlock(&context_mutex);
        return status;
    }
    pthread_mutex_unlock(&context_mutex);
    if(!atomic_load(&eye_initialized) && !atomic_load(&eye_v1_initialized)) return SR_NOT_INITIAL;
    if(!needed) return SR_NULL_POINTER;
    double result;int32_t status=eye_parameter_request(3,0,&result);
    if(status==SR_WORK) {
        if(result!=0.0 && result!=1.0) return SR_DATA_NOT_FOUND;
        *needed=(uint8_t)result;
    }
    return status;
}

/* Experimental local calibration bridge. Every request is bounded; a timed
 * out mutating request may already have been accepted and is never retried. */
/* Internal only. A missing camera module has different SDK polling semantics
 * from an active module returning an error for a particular handle. */
enum { CALIBRATION_ENDPOINT_ABSENT = -10000 };
static int32_t local_calibration_request(uint32_t operation,int32_t handle,int32_t command,
                                         const float values[3],int32_t *returned_handle,
                                         int32_t *htc_error,int32_t *outcome,int *lost_reply) {
    const char *dir=getenv("SRANIPAL_LINUX_FRAME_DIR"),*runtime=getenv("XDG_RUNTIME_DIR");
    struct sockaddr_un addr={.sun_family=AF_UNIX};
    int n=dir?snprintf(addr.sun_path,sizeof addr.sun_path,"%s/eye-calibration.sock",dir)
        :runtime?snprintf(addr.sun_path,sizeof addr.sun_path,"%s/sranipal-linux/eye-calibration.sock",runtime):-1;
    if(!dir && !runtime) return CALIBRATION_ENDPOINT_ABSENT;
    if(n<0 || (size_t)n>=sizeof addr.sun_path) return SR_DATA_NOT_FOUND;
    int fd=socket(AF_UNIX,SOCK_STREAM|SOCK_CLOEXEC|SOCK_NONBLOCK,0);
    if(fd<0) return SR_DATA_NOT_FOUND;
    int32_t status=SR_DATA_NOT_FOUND;int64_t now=monotonic_ms(),deadline=now+500;
    if(now<0) goto done;
    if(connect(fd,(struct sockaddr*)&addr,sizeof addr)<0) {
        if(errno==ENOENT || errno==ECONNREFUSED) { status=CALIBRATION_ENDPOINT_ABSENT; goto done; }
        if(errno!=EINPROGRESS || !wait_socket(fd,POLLOUT,deadline)) goto done;
        int error=0;socklen_t size=sizeof error;
        if(getsockopt(fd,SOL_SOCKET,SO_ERROR,&error,&size)!=0) goto done;
        if(error) {
            if(error==ENOENT || error==ECONNREFUSED) status=CALIBRATION_ENDPOINT_ABSENT;
            goto done;
        }
    }
    struct ucred peer;socklen_t peer_size=sizeof peer;
    if(getsockopt(fd,SOL_SOCKET,SO_PEERCRED,&peer,&peer_size)!=0 || peer.uid!=getuid()) goto done;
    unsigned char request[32]={0},reply[20];
    memcpy(request,"SRCALIB1",8);memcpy(request+8,&operation,4);
    memcpy(request+12,&handle,4);memcpy(request+16,&command,4);
    if(values) memcpy(request+20,values,12);
    if(!transfer_socket(fd,request,sizeof request,1,deadline) ||
       !transfer_socket(fd,reply,sizeof reply,0,deadline)) {
        if(lost_reply) *lost_reply = 1;
        goto done;
    }
    memcpy(&status,reply,4);
    if(status==SR_WORK) {
        if(returned_handle) memcpy(returned_handle,reply+4,4);
        if(htc_error) memcpy(htc_error,reply+12,4);
        if(outcome) memcpy(outcome,reply+16,4);
    } else if(status!=SR_INVALID_INPUT && status!=SR_DATA_NOT_FOUND && status!=SR_NOT_INITIAL && status!=1017 && status!=1025)
        status=SR_DATA_NOT_FOUND;
done:
    close(fd);return status;
}
static int32_t calibration_request(uint32_t operation,int32_t handle,int32_t command,
                                   const float values[3],int32_t *returned_handle,
                                   int32_t *htc_error,int32_t *outcome) {
    pthread_mutex_lock(&context_mutex);
    int32_t camera = hosted_camera[0] >= 0 ? hosted_camera[0] : hosted_camera[2];
    if(camera >= 0) {
        int32_t status;
        if(operation == 1) {
            int32_t words[2] = {0};
            status = module_exchange_locked(19, camera, 4, 4, words, sizeof words);
            if(status == SR_WORK) *returned_handle = words[0];
        } else {
            int32_t property = operation == 2 ? 5 : operation == 5 ? 6 : command;
            unsigned char payload[16];
            size_t size = sizeof handle;
            memcpy(payload, &handle, size);
            if(operation == 3 && (command == 7 || command == 10)) {
                memcpy(payload + size, values, 3 * sizeof(float));
                size = sizeof payload;
            }
            status = module_io_locked(20, camera, property, 4, NULL, 0, payload, size);
            if(operation == 5 && status == SR_WORK) {
                *htc_error = 0;
                *outcome = 1;
            }
        }
        pthread_mutex_unlock(&context_mutex);
        return status;
    }
    pthread_mutex_unlock(&context_mutex);
    if(operation == 1) {
        int32_t token[2] = {0};
        if(getrandom(token,sizeof token,0) == (ssize_t)sizeof token && (token[0] || token[1])) {
            int lost = 0;
            int32_t status = local_calibration_request(1,token[0],token[1],NULL,returned_handle,NULL,NULL,&lost);
            if(lost || (status == SR_WORK && *returned_handle <= 0)) {
                status = local_calibration_request(12,token[0],token[1],NULL,returned_handle,NULL,NULL,NULL);
                if(status != SR_WORK) return SR_DATA_NOT_FOUND;
            }
            return status;
        }
    }
    return local_calibration_request(operation,handle,command,values,returned_handle,htc_error,outcome,NULL);
}
static int32_t calibration_sdk_status(int32_t status) {
    return status == CALIBRATION_ENDPOINT_ABSENT ? 1025 : status;
}
int32_t EyeCalibration_Initial(int32_t *handle) {
    int32_t config_status = refresh_eye_configuration(0);
    if(config_status != SR_WORK) return config_status;
    if(!handle) return SR_NULL_POINTER;
    int32_t received=0;
    int32_t status=calibration_request(1,0,0,NULL,&received,NULL,NULL);
    if(status==SR_WORK) {
        if(received<=0) return SR_DATA_NOT_FOUND;
        *handle=received;
    }
    return calibration_sdk_status(status);
}
int32_t EyeCalibration_Release(int32_t handle) {
    if(eye_tracking_disabled()) return SR_EYE_TRACKING_DISABLED;
    return calibration_sdk_status(calibration_request(2,handle,0,NULL,NULL,NULL,NULL));
}
int32_t EyeCalibration_SendCommand(int32_t handle,int32_t command,const void *payload,int32_t size) {
    if(eye_tracking_disabled()) return SR_EYE_TRACKING_DISABLED;
    float values[3]={0};
    if(command<7 || command>12) return SR_INVALID_INPUT;
    if(command==7 || command==10) {
        size_t needed=command==7?sizeof(float):3*sizeof(float);
        if(!payload) return SR_NULL_POINTER;
        if(size<0 || (size_t)size<needed) return SR_INVALID_INPUT;
        /* The reference packs three floats for both commands. The IPD
         * handler consumes only the first, also accepted by legacy callers. */
        size_t copied = (size_t)size >= sizeof values ? sizeof values : needed;
        memcpy(values,payload,copied);
        for(size_t i=0;i<needed/sizeof(float);i++) if(!isfinite(values[i])) return SR_INVALID_INPUT;
    }
    return calibration_sdk_status(calibration_request(3,handle,command,values,NULL,NULL,NULL));
}
uint8_t EyeCalibration_GetLastCommandError(int32_t handle,int32_t *error) {
    if(eye_tracking_disabled()) return 1;
    if(!error) return 0;
    int32_t htc=INT32_MIN,outcome=0;
    int32_t status=calibration_request(5,handle,0,NULL,NULL,&htc,&outcome);
    if(status==CALIBRATION_ENDPOINT_ABSENT) return 1;
    if(status==SR_DATA_NOT_FOUND) { *error=SR_DATA_NOT_FOUND;return 0; }
    if(status!=SR_WORK) { *error=status;return 1; }
    /* 319 is the original camera DLL's unknown-error mapping. A successful
     * device stop still needs service-side follow-up and cannot be reported
     * as success solely on the basis of the USB acknowledgment. */
    *error=(htc==INT32_MIN || outcome!=1)?319:htc;
    return 1;
}
/* A non-null image is an additional predictor output in the hosted SDK.
 * Keep the original Linux weights-only file transport usable on its own. */
static int lip_preview_requested(int type, const void *image) {
    if(!image || !atomic_load(&registered_context_ready)) return 0;
    pthread_mutex_lock(&context_mutex);
    int required = hosted_prediction[type] >= 0;
    pthread_mutex_unlock(&context_mutex);
    return required;
}

int32_t GetLipData_v2(SRLipDataV2 *data) {
    refresh_runtime_context();
    if(!atomic_load(&lip_initialized)) return SR_NOT_INITIAL;
    if(!data) return SR_NULL_POINTER;
    int32_t status;
    if(hosted_lip_data(3, data, data->image, &status)) return status;
    LipWire d;
    if(!read_frame_full(3,&d,sizeof d,NULL,data->image,NULL,lip_preview_requested(3,data->image))) return SR_DATA_NOT_FOUND;
    data->frame=d.frame; data->time=d.time;
    memcpy(data->weights,d.weights,sizeof d.weights);
    return SR_WORK;
}
int32_t GetLipData(SRLipData *data) {
    refresh_runtime_context();
    if(!atomic_load(&lip_v1_initialized)) return SR_NOT_INITIAL;
    if(!data) return SR_NULL_POINTER;
    int32_t status;
    if(hosted_lip_data(1, data, data->image, &status)) return status;
    LipWireV1 d;
    if(!read_frame_full(4,&d,sizeof d,NULL,data->image,NULL,lip_preview_requested(1,data->image))) return SR_DATA_NOT_FOUND;
    data->frame=d.frame; data->time=d.time;
    memcpy(data->weights,d.weights,sizeof d.weights);
    return SR_WORK;
}

/* One atomic publication supplies both the expression weights and optional pixels. */
int32_t SRanipalLinux_GetLipFrameWithPreview(SRLipDataV2 *data, void *image, int32_t size, int32_t *has_image) {
    if(!data || !image || !has_image) return SR_NULL_POINTER;
    if(size<LIP_PREVIEW_SIZE) return SR_INVALID_INPUT;
    if(atomic_load(&hosted_module_seen[3])) refresh_runtime_context();
    if(!atomic_load(&lip_initialized)) return SR_NOT_INITIAL;
    LipWire frame;
    int result;
    int32_t status = extension_frame(3, &frame, sizeof frame, image, NULL, NULL, &result);
    if(status != SR_WORK) return status;
    data->frame = frame.frame;
    data->time = frame.time;
    memcpy(data->weights, frame.weights, sizeof frame.weights);
    *has_image = result == FRAME_READ_WITH_PREVIEW;
    return SR_WORK;
}

/* Linux extension: preview bytes are returned only when present in the same
 * fresh frame packet. The caller must compare sequence with its tracking data. */
int32_t SRanipalLinux_GetEyePreview(void *image,int32_t size,int32_t *sequence,int32_t *timestamp) {
    if(!image || !sequence || !timestamp) return SR_NULL_POINTER;
    if(size<20000) return SR_INVALID_INPUT;
    SREyeDataV2 frame;
    int32_t has_image;
    int32_t status = SRanipalLinux_GetEyeFrameWithPreview(&frame, image, size, &has_image);
    if(status != SR_WORK) return status;
    if(!has_image) return SR_DATA_NOT_FOUND;
    *sequence = frame.frame_sequence;
    *timestamp = frame.timestamp;
    return SR_WORK;
}
int32_t SRanipalLinux_GetLipPreview(void *image,int32_t size,int32_t *sequence,int32_t *timestamp) {
    if(!image || !sequence || !timestamp) return SR_NULL_POINTER;
    SRLipDataV2 frame;
    int32_t has_image;
    int32_t status = SRanipalLinux_GetLipFrameWithPreview(&frame, image, size, &has_image);
    if(status != SR_WORK) return status;
    if(!has_image) return SR_DATA_NOT_FOUND;
    *sequence = frame.frame;
    *timestamp = frame.time;
    return SR_WORK;
}

/* Hosted callbacks consume the original camera and predictor PUB streams.
 * The standalone extension retains its latest-frame transport. Either host
 * transport may coalesce producer updates; OS thread timing is not reproduced. */
static pthread_mutex_t callback_lock=PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t callback_changed=PTHREAD_COND_INITIALIZER;
typedef struct {
    SREyeCallback function;
    uint64_t id;
} EyeCallbackRegistration;
static EyeCallbackRegistration *callbacks[2];
static uint64_t last_registration_id;
static size_t callback_counts[2],callback_capacities[2];
static pthread_t callback_thread;
static int callback_started,callback_stopping;
static SREyeCallback active_callback;
static int active_version;
static uint64_t callback_generation[2], active_generation, active_registration;

static int registration_present(int version,uint64_t id) {
    for(size_t i=0;i<callback_counts[version];i++)
        if(callbacks[version][i].id==id) return 1;
    return 0;
}
/* Invalidation runs under the context lock. Only wait for user code after
 * releasing that lock, since callbacks may themselves invoke SDK methods. */
static int retire_eye_callbacks(int version) {
    pthread_mutex_lock(&callback_lock);
    int had_callbacks = callback_counts[version] != 0;
    callback_counts[version]=0;
    ++callback_generation[version];
    pthread_mutex_unlock(&callback_lock);
    return had_callbacks;
}

static void wait_for_retired_callbacks(int version) {
    pthread_mutex_lock(&callback_lock);
    while(callback_started && active_callback && active_version==version &&
          active_generation!=callback_generation[version] && !pthread_equal(pthread_self(),callback_thread))
        pthread_cond_wait(&callback_changed,&callback_lock);
    pthread_mutex_unlock(&callback_lock);
}
/* FrameLease publishes by rename. Watching the directory wakes the worker on
 * replacement; a bounded poll also supports unavailable watches and teardown. */
static int open_frame_watch(void) {
    char path[4096];
    const char *dir = frame_directory(path, sizeof path);
    if(!dir) return -1;
    int fd = inotify_init1(IN_NONBLOCK | IN_CLOEXEC);
    if(fd >= 0 && inotify_add_watch(fd, dir, IN_MOVED_TO | IN_DELETE_SELF | IN_MOVE_SELF | IN_ONLYDIR) < 0) {
        close(fd);
        return -1;
    }
    return fd;
}

typedef struct {
    int fd;
    uint16_t port;
    uint64_t registration;
    int64_t retry_at;
    size_t header_used, payload_used;
    unsigned char header[8], payload[20208];
} EyeSubscription;

/* In the public client each (module, field 0, internal handler) is a separate
 * subscription. Both SDK versions use the same internal camera handler. */
enum { CAMERA_HANDLER, LEGACY_HANDLER, MODERN_HANDLER, EYE_HANDLERS };
typedef struct EyeCallbackModule {
    struct EyeCallbackModule *next;
    int32_t id;
    EyeSubscription *streams[EYE_HANDLERS];
} EyeCallbackModule;
static EyeCallbackModule *callback_modules;
static uint64_t last_subscription;

/* The subscription table and all sockets/parsers in it belong to context_mutex. */
static EyeCallbackModule *find_callback_module(int32_t id) {
    for(EyeCallbackModule *m=callback_modules; m; m=m->next)
        if(m->id==id) return m;
    return NULL;
}

static void close_eye_subscription(EyeSubscription *stream) {
    if(stream->fd >= 0) close(stream->fd);
    stream->fd = -1;
    stream->header_used = stream->payload_used = 0;
}

static void clear_eye_subscriptions_locked(void) {
    while(callback_modules) {
        EyeCallbackModule *m = callback_modules;
        callback_modules = m->next;
        for(int i=0; i<EYE_HANDLERS; i++) if(m->streams[i]) {
            close_eye_subscription(m->streams[i]);
            free(m->streams[i]);
        }
        free(m);
    }
}

static int32_t change_internal_handler(int32_t id, int handler, int add) {
    EyeCallbackModule *m = find_callback_module(id);
    if(!add) {
        if(!m) return 1;
        if(!m->streams[handler]) return 3;
        close_eye_subscription(m->streams[handler]);
        free(m->streams[handler]);
        m->streams[handler] = NULL;
        return SR_WORK;
    }
    if(m && m->streams[handler]) return SR_WORK;
    unsigned char info[20] = {0};
    int32_t status = module_exchange_locked(21, id, 0, 0, info, sizeof info);
    if(status || context_fd < 0) return status ? status : SR_NOT_INITIAL;
    EyeSubscription *stream = calloc(1, sizeof *stream);
    if(!stream) return SR_DATA_NOT_FOUND;
    if(!m) {
        m = calloc(1, sizeof *m);
        if(!m) { free(stream); return SR_DATA_NOT_FOUND; }
        m->id = id;
        m->next = callback_modules;
        callback_modules = m;
    }
    memcpy(&stream->port, info+12, sizeof stream->port);
    stream->fd = -1;
    stream->registration = ++last_subscription;
    m->streams[handler] = stream;
    return SR_WORK;
}

/* A camera-only Initial acquired no predictor. Attach just that missing module
 * when the host confirms image availability. The original camera and callbacks
 * keep their ownership and registration throughout the device change. */
static void attach_eye_predictor_locked(int type) {
    int32_t id = -1;
    int version = type == 2;
    int32_t status = module_exchange_locked(10, version ? 14 : 12, 0, 0, &id, sizeof id);
    if(status || context_fd < 0) return;
    if(id < 0 || id > INT16_MAX) { drop_context_locked(); return; }
    status = module_exchange_locked(11, id, 0, 0, NULL, 0);
    if(status && status != SR_INVALID_CHANGE) return;
    if(module_exchange_locked(12, id, 0, 0, NULL, 0) != SR_WORK) return;
    status = module_exchange_locked(16, sdk_camera[0], id, 1, NULL, 0);
    if(!status) {
        pthread_mutex_lock(&callback_lock);
        int subscribed = callback_counts[version] != 0;
        pthread_mutex_unlock(&callback_lock);
        if(subscribed)
            status = change_internal_handler(id, version ? MODERN_HANDLER : LEGACY_HANDLER, 1);
    }
    if(!status) {
        sdk_prediction[type] = hosted_prediction[type] = id;
        wearable_only_prediction[type] = 0;
    } else if(context_fd >= 0) {
        // Release just this PID's start ownership. Another client may share the predictor.
        (void)module_exchange_locked(13, id, 0, 0, NULL, 0);
    }
}

static void refresh_eye_layout_locked(int type) {
    if(!supports_snapshot(SNAPSHOT_EYE) || layout_query_unsupported ||
       !atomic_load(initialized_modules[type]) || hosted_camera[type] < 0 ||
       (hosted_prediction[type] < 0 && !wearable_only_prediction[type])) return;
    int64_t now = monotonic_ms();
    if(now < next_layout_check[type]) return;
    next_layout_check[type] = now + 100;
    uint8_t images = 0;
    int32_t status = module_exchange_locked(19, hosted_camera[type], 0x5352, 0, &images, sizeof images);
    if(status == SR_INVALID_INPUT) layout_query_unsupported = 1;
    if(status || context_fd < 0) return;
    wearable_layout[type] = !images;
    if(images && wearable_only_prediction[type]) attach_eye_predictor_locked(type);
}

static int32_t change_host_handlers_locked(int version, int add) {
    int type = version ? 2 : 0;
    int32_t status = change_internal_handler(sdk_camera[0], CAMERA_HANDLER, add);
    if(!status && callback_prediction_enabled && !wearable_only_prediction[type])
        status = change_internal_handler(sdk_prediction[type], version ? MODERN_HANDLER : LEGACY_HANDLER, add);
    return status;
}

static void release_eye_callbacks_locked(int version) {
    if(retire_eye_callbacks(version) && atomic_load(&registered_context_ready))
        (void)change_host_handlers_locked(version, 0);
}

/* This is the existing nanomsg SUB/PUB handshake, with no private fields. */
static int open_eye_subscription(uint16_t port) {
    struct sockaddr_in address = {.sin_family=AF_INET,
        .sin_addr.s_addr=htonl(INADDR_LOOPBACK), .sin_port=htons(port)};
    int fd = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    if(fd < 0) return -1;
    int64_t deadline = monotonic_ms()+250;
    if(connect(fd, (struct sockaddr *)&address, sizeof address) < 0) {
        int error = 0;
        socklen_t length = sizeof error;
        if(errno != EINPROGRESS || !wait_socket(fd, POLLOUT, deadline) ||
           getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &length) < 0 || error) goto failed;
    }
    unsigned char hello[8] = {0,'S','P',0,0,33,0,0}, reply[8];
    if(!transfer_socket(fd, hello, sizeof hello, 1, deadline) ||
       !transfer_socket(fd, reply, sizeof reply, 0, deadline)) goto failed;
    hello[5] = 32;
    if(memcmp(hello, reply, sizeof hello)) goto failed;
    return fd;
failed:
    close(fd);
    return -1;
}

/* Retain partial frames between polls instead of blocking a callback worker
 * on a slow subscriber peer. The known module layouts bound every read. */
static int read_eye_subscription(EyeSubscription *stream, size_t expected) {
    if(stream->fd < 0) return 0;
    for(;;) {
        unsigned char *destination;
        size_t remaining;
        if(stream->header_used < sizeof stream->header) {
            destination = stream->header + stream->header_used;
            remaining = sizeof stream->header - stream->header_used;
        } else {
            destination = stream->payload + stream->payload_used;
            remaining = expected - stream->payload_used;
        }
        ssize_t count = recv(stream->fd, destination, remaining, MSG_DONTWAIT);
        if(count < 0 && errno == EINTR) continue;
        if(count < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) return 0;
        if(count <= 0) goto failed;
        if(stream->header_used < sizeof stream->header) {
            stream->header_used += (size_t)count;
            if(stream->header_used == sizeof stream->header) {
                uint64_t length;
                memcpy(&length, stream->header, sizeof length);
                if(be64toh(length) != expected || expected > sizeof stream->payload) goto failed;
            }
        } else {
            stream->payload_used += (size_t)count;
            if(stream->payload_used == expected) {
                stream->header_used = stream->payload_used = 0;
                return 1;
            }
        }
    }
failed:
    close_eye_subscription(stream);
    stream->retry_at = monotonic_ms()+250;
    return 0;
}

static void project_subscribed_eye(SREyeDataV2 *sample, const unsigned char *camera,
                                   const float *prediction, int version, int camera_only) {
    memcpy(&sample->frame_sequence, camera+20000, 4);
    memcpy(&sample->timestamp, camera+20004, 4);
    memcpy(&sample->verbose, camera+20008, sizeof sample->verbose);
    if(camera_only) {
        sample->no_user = (sample->verbose.left.validity | sample->verbose.right.validity) & 1;
    } else {
        sample->no_user = prediction[0] > 0;
        sample->verbose.left.openness = prediction[2];
        sample->verbose.right.openness = prediction[3];
        if(version) {
            sample->left_expression = (SRExpression){prediction[4],prediction[6],prediction[8]};
            sample->right_expression = (SRExpression){prediction[5],prediction[7],prediction[9]};
        }
    }
}

/* INFO was accepted on the registering thread. Establishing a subscriber
 * connection is asynchronous, including when the peer supplies a dead port.
 * A registration ID prevents a late connection from reviving a retired stream. */
static void connect_next_eye_subscription(void) {
    int handler = -1;
    int32_t module = -1;
    uint16_t port = 0;
    uint64_t registration = 0;
    pthread_mutex_lock(&context_mutex);
    int64_t now = monotonic_ms();
    for(EyeCallbackModule *m=callback_modules; m && !port; m=m->next) {
        for(int i=0; i<EYE_HANDLERS; i++) {
            EyeSubscription *stream = m->streams[i];
            if(stream && stream->fd < 0 && stream->port && now >= stream->retry_at) {
                module = m->id; handler = i; port = stream->port;
                registration = stream->registration;
                break;
            }
        }
    }
    pthread_mutex_unlock(&context_mutex);
    if(!port) return;
    int fd = open_eye_subscription(port);
    pthread_mutex_lock(&context_mutex);
    EyeCallbackModule *m = find_callback_module(module);
    EyeSubscription *stream = m ? m->streams[handler] : NULL;
    if(stream && stream->registration == registration) {
        stream->fd = fd;
        stream->retry_at = monotonic_ms()+250;
    } else if(fd >= 0) close(fd);
    pthread_mutex_unlock(&context_mutex);
}

/* All reads are nonblocking. A poll descriptor is only a wake hint: the next
 * iteration always looks up the current streams under the context lock. */
static int receive_eye_subscriptions(int version, SREyeDataV2 *sample, int *fresh, int *camera_only,
                                     float legacy[6], float modern[30], struct pollfd wake[EYE_HANDLERS]) {
    connect_next_eye_subscription();
    pthread_mutex_lock(&context_mutex);
    int hosted = context_fd >= 0 && atomic_load(&registered_context_ready);
    if(hosted) {
        int type = version ? 2 : 0;
        refresh_eye_layout_locked(type);
        *camera_only = !callback_prediction_enabled || wearable_only_prediction[type] || wearable_layout[type];
        for(int i=LEGACY_HANDLER; i<=MODERN_HANDLER; i++) {
            for(EyeCallbackModule *m=callback_modules; m; m=m->next) {
                EyeSubscription *stream = m->streams[i];
                if(!stream) continue;
                if(read_eye_subscription(stream, i == LEGACY_HANDLER ? 20032 : 20128))
                    memcpy(i == LEGACY_HANDLER ? legacy : modern, stream->payload,
                           (i == LEGACY_HANDLER ? 6 : 30)*sizeof(float));
                if(stream->fd >= 0) wake[i].fd = stream->fd;
            }
        }
        for(EyeCallbackModule *m=callback_modules; m; m=m->next) {
            EyeSubscription *stream = m->streams[CAMERA_HANDLER];
            if(!stream) continue;
            if(stream->fd >= 0) wake[CAMERA_HANDLER].fd = stream->fd;
            if(read_eye_subscription(stream, 20208)) {
                project_subscribed_eye(sample, stream->payload, version ? modern : legacy, version, *camera_only);
                *fresh = 1;
                break;
            }
        }
    }
    pthread_mutex_unlock(&context_mutex);
    return hosted;
}

static void *eye_callback_worker(void *unused) {
    (void)unused;
    FrameIdentity last = {0};
    SRExpression left_expression = {0}, right_expression = {0};
    float cached_legacy[6] = {0}, cached_modern[30] = {0};
    int watch = -1;
    int64_t next_watch_attempt = 0;
    for(;;) {
        pthread_mutex_lock(&callback_lock);
        while(!callback_stopping && callback_counts[0]+callback_counts[1]==0) {
            if(watch >= 0) { close(watch); watch = -1; }
            next_watch_attempt = 0;
            pthread_cond_wait(&callback_changed,&callback_lock);
        }
        int stopping=callback_stopping;
        int version=callback_counts[0]?0:1;
        uint64_t generation=callback_generation[version];
        pthread_mutex_unlock(&callback_lock);
        if(stopping) break;
        SREyeDataV2 sample = {0};
        FrameIdentity current = {0};
        refresh_runtime_context();
        int camera_only = 0;
        struct pollfd notifications[4];
        for(int i=0; i<4; i++) notifications[i] = (struct pollfd){.fd=-1, .events=POLLIN};
        EyeAux auxiliary;
        int fresh = 0, result = 0;
        int hosted = receive_eye_subscriptions(version, &sample, &fresh, &camera_only,
                                               cached_legacy, cached_modern, notifications+1);
        if(hosted) {
            if(watch >= 0) { close(watch); watch = -1; }
        } else {
            if(watch < 0 && monotonic_ms() >= next_watch_attempt) {
                watch = open_frame_watch();
                next_watch_attempt = monotonic_ms() + 250;
            }
            camera_only = camera_only_eye(version ? 2 : 0);
            result = read_frame_full(2,&sample,sizeof sample,&current,NULL,(camera_only || !version) ? &auxiliary : NULL,0);
            if(result == FRAME_READ_MEASUREMENTS) camera_only = 1;
            fresh = result && !(camera_only && result == FRAME_READ_OK) &&
                    (current.ns != last.ns || current.inode != last.inode || current.device != last.device);
        }
        if(fresh) {
            if(camera_only) {
                if(!hosted && result != FRAME_READ_MEASUREMENTS) sample.verbose = auxiliary.verbose;
                sample.no_user = (sample.verbose.left.validity | sample.verbose.right.validity) & 1;
                sample.left_expression = left_expression;
                sample.right_expression = right_expression;
            }
            if(!hosted && !camera_only && !version && result == FRAME_READ_WITH_PREVIEW)
                project_legacy_eye(&sample,&auxiliary);
            SREyeData legacy={.no_user=sample.no_user,.frame_sequence=sample.frame_sequence,
                              .timestamp=sample.timestamp,.verbose=sample.verbose};
            /* Original SDK dispatches legacy callbacks if any are registered,
             * and dispatches v2 only when the legacy list is empty. */
            {
                EyeCallbackRegistration *snapshot=NULL;size_t count;
                pthread_mutex_lock(&callback_lock);
                count = version == (callback_counts[0]?0:1) && generation == callback_generation[version]
                        ? callback_counts[version] : 0;
                if(count && !hosted) last=current;
                if(count && version && !camera_only) {
                    left_expression = sample.left_expression;
                    right_expression = sample.right_expression;
                }
                if(count) {
                    snapshot=malloc(count*sizeof *snapshot);
                    if(snapshot) memcpy(snapshot,callbacks[version],count*sizeof *snapshot);
                    else count=0;
                }
                pthread_mutex_unlock(&callback_lock);
                for(size_t i=0;i<count;i++) {
                    pthread_mutex_lock(&callback_lock);
                    int initialized=version?atomic_load(&eye_initialized):atomic_load(&eye_v1_initialized);
                    if(callback_stopping || !(hosted ? atomic_load(&registered_context_ready) : initialized) ||
                       !snapshot[i].function || generation!=callback_generation[version] ||
                       !registration_present(version,snapshot[i].id)) {
                        pthread_mutex_unlock(&callback_lock);continue;
                    }
                    active_callback=snapshot[i].function;active_version=version;active_generation=generation;
                    active_registration=snapshot[i].id;
                    pthread_mutex_unlock(&callback_lock);
                    snapshot[i].function(version?(void*)&sample:(void*)&legacy);
                    pthread_mutex_lock(&callback_lock);
                    active_callback=NULL;pthread_cond_broadcast(&callback_changed);
                    pthread_mutex_unlock(&callback_lock);
                }
                free(snapshot);
            }
        }
        notifications[0].fd = watch;
        if(poll(notifications, 4, 8) > 0 && watch >= 0) {
            struct pollfd notification = notifications[0];
            int lost = notification.revents & (POLLERR | POLLHUP | POLLNVAL);
            if(notification.revents & POLLIN) {
                _Alignas(struct inotify_event) char events[4096];
                ssize_t size = read(watch, events, sizeof events);
                if(size < 0 && errno != EINTR && errno != EAGAIN) lost = 1;
                for(ssize_t offset = 0; offset < size;) {
                    const struct inotify_event *event = (const struct inotify_event *)(events + offset);
                    if(event->mask & (IN_IGNORED | IN_DELETE_SELF | IN_MOVE_SELF | IN_Q_OVERFLOW)) lost = 1;
                    offset += sizeof *event + event->len;
                }
            }
            if(lost) {
                close(watch);
                watch = -1;
                next_watch_attempt = 0;
            }
        }
    }
    if(watch >= 0) close(watch);
    return NULL;
}
/* context_mutex serializes changes to public lists with their two synchronous
 * client registrations and with Release. Never wait for application code while
 * holding that mutex; a callback can call any SDK method or remove itself. */
static int32_t change_eye_callback(int version, SREyeCallback callback, int add) {
    pthread_mutex_lock(&context_mutex);
    int32_t status = SR_WORK;
    uint64_t removed = 0;
    int hosted = atomic_load(&registered_context_ready);
    if(!hosted && !atomic_load(initialized_modules[version ? 2 : 0])) {
        status = SR_NOT_INITIAL;
        goto done;
    }
    if(!hosted && !callback) { status = SR_NULL_POINTER; goto done; }
    pthread_mutex_lock(&callback_lock);
    if(callback_stopping) { status = SR_DATA_NOT_FOUND; goto unlock_list; }
    size_t count = callback_counts[version], index = 0;
    while(index<count && callbacks[version][index].function!=callback) index++;
    if(add) {
        if(index<count) goto unlock_list;
        if(count == callback_capacities[version]) {
            size_t cap = callback_capacities[version];
            if(cap>SIZE_MAX/2/sizeof(EyeCallbackRegistration)) { status=SR_DATA_NOT_FOUND; goto unlock_list; }
            cap = cap ? cap*2 : 8;
            EyeCallbackRegistration *grown = realloc(callbacks[version],cap*sizeof *grown);
            if(!grown) { status=SR_DATA_NOT_FOUND; goto unlock_list; }
            callbacks[version]=grown;callback_capacities[version]=cap;
        }
        if(hosted && count==0) {
            /* A failed INFO read can retire the entire context. */
            pthread_mutex_unlock(&callback_lock);
            status = change_host_handlers_locked(version, 1);
            if(status) goto done;
            pthread_mutex_lock(&callback_lock);
        }
        if(!callback_started) {
            if(pthread_create(&callback_thread,NULL,eye_callback_worker,NULL)!=0) {
                status=SR_DATA_NOT_FOUND;goto unlock_list;
            }
            callback_started=1;
        }
        callbacks[version][callback_counts[version]++]=(EyeCallbackRegistration){
            .function=callback, .id=++last_registration_id
        };
        pthread_cond_signal(&callback_changed);
    } else {
        if(index<count) {
            removed = callbacks[version][index].id;
            memmove(&callbacks[version][index],&callbacks[version][index+1],
                    (count-index-1)*sizeof callbacks[version][0]);
            --callback_counts[version];
            if(!callback_counts[version]) ++callback_generation[version];
        }
        if(hosted && callback_counts[version]==0) {
            pthread_mutex_unlock(&callback_lock);
            status = change_host_handlers_locked(version, 0);
            goto done;
        }
    }
unlock_list:
    pthread_mutex_unlock(&callback_lock);
done:
    pthread_mutex_unlock(&context_mutex);
    if(removed) {
        pthread_mutex_lock(&callback_lock);
        while(active_callback && active_registration==removed && !pthread_equal(pthread_self(),callback_thread))
            pthread_cond_wait(&callback_changed,&callback_lock);
        pthread_mutex_unlock(&callback_lock);
    }
    return status;
}
int32_t RegisterEyeDataCallback(SREyeCallback callback) { return change_eye_callback(0,callback,1); }
int32_t UnregisterEyeDataCallback(SREyeCallback callback) { return change_eye_callback(0,callback,0); }
int32_t RegisterEyeDataCallback_v2(SREyeCallback callback) { return change_eye_callback(1,callback,1); }
int32_t UnregisterEyeDataCallback_v2(SREyeCallback callback) { return change_eye_callback(1,callback,0); }
__attribute__((destructor)) static void shutdown_eye_callbacks(void) {
    /* Unloading a client library is not the explicit global DestroyContext
     * command. Close this connection without tearing down other clients. */
    pthread_mutex_lock(&context_mutex);
    drop_context_locked();
    pthread_mutex_unlock(&context_mutex);
    pthread_mutex_lock(&callback_lock);callback_stopping=1;
    pthread_cond_broadcast(&callback_changed);int started=callback_started;
    pthread_mutex_unlock(&callback_lock);
    if(started && !pthread_equal(pthread_self(),callback_thread)) pthread_join(callback_thread,NULL);
    if(!started || !pthread_equal(pthread_self(),callback_thread)) {
        free(callbacks[0]);free(callbacks[1]);
    }
}
