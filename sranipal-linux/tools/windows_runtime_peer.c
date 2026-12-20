/* Offline interoperability probe. This Wine process also supplies the runtime
 * process name checked by the original SDK. All service work runs on Linux. */
#include <windows.h>
#include <stdio.h>
#include <string.h>
#include "../native/sranipal_linux.h"

static int configure(HKEY root, const char *program, char **ports) {
    HKEY key;
    if(RegCreateKeyExA(root, "Software\\VIVE\\SRWorks\\SRanipal", 0, NULL, 0,
                       KEY_WRITE, NULL, &key, NULL)) return 0;
    const char *names[] = {"ModuleFileName", "PortMaster", "PortAlive"};
    const char *values[] = {program, ports[0], ports[1]};
    int ok = 1;
    for(int i=0; i<3; ++i)
        if(RegSetValueExA(key,names[i],0,REG_SZ,(const BYTE *)values[i],strlen(values[i])+1)) ok=0;
    RegCloseKey(key);
    return ok;
}

typedef struct {
    short reserved, field;
    int padding;
    size_t length;
    void *buffer;
} DataDescriptor;
_Static_assert(sizeof(DataDescriptor)==24, "ViveSR x64 descriptor");

static HANDLE prediction_ready;
static int prediction_kind;

static void WINAPI receive_prediction(const unsigned char *payload) {
    int count = prediction_kind==12 ? 6 : 30;
    for(int i=0;i<count;i++) {
        float value;
        memcpy(&value,payload+4*i,sizeof value);
        if(value!=(prediction_kind+i)/64.0f) return;
    }
    const unsigned char *image = payload+count*4;
    for(int i=0;i<20000;i++) if(image[i]!=(unsigned char)i) return;
    int meta[2];
    memcpy(meta,image+20000,sizeof meta);
    if(meta[0]==725 && meta[1]==917) SetEvent(prediction_ready);
}

static void WINAPI receive_face_module(const unsigned char *payload) {
    int count = prediction_kind==9 ? 0 : prediction_kind==10 ? 27 : 60;
    for(int i=0;i<count;i++) {
        float value;
        memcpy(&value,payload+4*i,sizeof value);
        if(value!=i/64.f) return;
    }
    const unsigned char *image = payload+count*4;
    for(int i=0;i<320000;i++) if(image[i]!=(unsigned char)i) return;
    int meta[2];
    memcpy(meta,image+320000,sizeof meta);
    if(meta[0]==981 && meta[1]==5012) SetEvent(prediction_ready);
}

static int check_face_subscription(int kind) {
    HMODULE client = GetModuleHandleA("ViveSR_Client.dll");
    int (WINAPI *module)(int,int *) = (void *)GetProcAddress(client,"ViveSR_CreateModule");
    int (WINAPI *subscribe)(int,int,void *) = (void *)GetProcAddress(client,"ViveSR_RegisterCallback");
    int (WINAPI *unsubscribe)(int,int,void *) = (void *)GetProcAddress(client,"ViveSR_UnregisterCallback");
    int id = -1;
    if(!module || !subscribe || !unsubscribe || module(kind,&id)) return 55;
    prediction_kind = kind;
    prediction_ready = CreateEventA(NULL,TRUE,FALSE,NULL);
    if(!prediction_ready || subscribe(id,0,receive_face_module)) return 56;
    DWORD received = WaitForSingleObject(prediction_ready,3000);
    if(unsubscribe(id,0,receive_face_module) || received!=WAIT_OBJECT_0) return 57;
    CloseHandle(prediction_ready);
    if(kind==9) {
        int (WINAPI *read)(int,DataDescriptor *,int) = (void *)GetProcAddress(client,"ViveSR_GetMultiData");
        int seq = 0, stamp = 0;
        static unsigned char image[320000];
        DataDescriptor fields[] = {{.field=2,.buffer=&stamp},{.field=0,.buffer=image},{.field=1,.buffer=&seq}};
        if(!read || read(id,fields,3) || seq!=981 || stamp!=5012) return 58;
        for(int i=0;i<320000;i++) if(image[i]!=(unsigned char)i) return 59;
    }
    printf("facial module %d callback matched preview, metadata and all prediction fields\n",kind);
    return 0;
}

static int check_eye_prediction(int kind) {
    HMODULE client = GetModuleHandleA("ViveSR_Client.dll");
    int (WINAPI *create)(int,int *) = (void *)GetProcAddress(client,"ViveSR_CreateModule");
    int (WINAPI *initialize)(int) = (void *)GetProcAddress(client,"ViveSR_InitialModule");
    int (WINAPI *start)(int) = (void *)GetProcAddress(client,"ViveSR_StartModule");
    int (WINAPI *read_data)(int,DataDescriptor *,int) = (void *)GetProcAddress(client,"ViveSR_GetMultiData");
    int (WINAPI *get_sizes)(int,DataDescriptor *,int) = (void *)GetProcAddress(client,"ViveSR_GetMultiDataSize");
    int (WINAPI *stop)(int) = (void *)GetProcAddress(client,"ViveSR_StopModule");
    if(!create || !initialize || !start || !read_data || !get_sizes || !stop) return 16;
    int id, sequence = 0, timestamp = 0;
    if(create(kind,&id) || initialize(id)) return 17;
    float values[31] = {0};
    unsigned char pixels[20001] = {0};
    int size = kind==12 ? 6 : 30;
    values[size] = 9;
    pixels[20000] = 73;
    DataDescriptor fields[] = {{.field=2,.buffer=&sequence}, {.field=3,.buffer=&timestamp},
                              {.field=0,.buffer=values}, {.field=1,.buffer=pixels}};
    if(get_sizes(id,fields,kind==12 ? 4 : 3) || fields[0].length!=4 || fields[1].length!=4 ||
       fields[2].length!=size*sizeof(float) || (kind==12 && fields[3].length!=20000)) return 24;
    printf("eye_module_%d output sizes verified before start\n",kind);
    if(start(id)) return 17;
    int (WINAPI *subscribe)(int,int,void *) = (void *)GetProcAddress(client,"ViveSR_RegisterCallback");
    int (WINAPI *unsubscribe)(int,int,void *) = (void *)GetProcAddress(client,"ViveSR_UnregisterCallback");
    prediction_kind = kind;
    prediction_ready = CreateEventA(NULL,TRUE,FALSE,NULL);
    if(!prediction_ready || !subscribe || !unsubscribe || subscribe(id,0,receive_prediction)) return 53;
    DWORD received_frame = WaitForSingleObject(prediction_ready,3000);
    if(unsubscribe(id,0,receive_prediction) || received_frame!=WAIT_OBJECT_0) return 54;
    CloseHandle(prediction_ready);
    printf("predictor %d callback matched %d floats, stereo pixels and metadata\n",kind,size);
    if(kind==14) {
        int missing = read_data(id,fields,3);
        printf("eye_v2_older_publication %d\n",missing);
        if(missing!=13 || sequence!=0 || timestamp!=0 || values[0]!=0) return 23;
    }
    if(read_data(id,fields,kind==12 ? 4 : 3) || sequence!=37 || timestamp!=159) return 18;
    for(int i=0;i<size;i++) if(values[i]!=(kind+i)/64.0f) return 19;
    if(kind==12) for(int i=0;i<20000;i++) if(pixels[i]!=(unsigned char)i) return 20;
    FILE *received = fopen(kind==12 ? "eye-12.bin" : "eye-14.bin","wb");
    if(!received) return 18;
    for(int i=0;i<3;i++) {
        if(read_data(id,fields,kind==12 ? 4 : 3) || sequence!=32+i || timestamp!=132+i) return 18;
        if(fwrite(values,sizeof(float),size,received)!=(size_t)size) return 19;
        if(kind==12 && fwrite(pixels,20000,1,received)!=1) return 20;
        if(pixels[20000]!=73 || values[size]!=9) return 21;
    }
    if(fclose(received)) return 21;
    printf("eye_prediction_module_%d read three inferred frames with %d floats and %d pixels each\n",
           kind,size,kind==12 ? 20000 : 0);
    return stop(id);
}

static int enable_eye_tracking_in_test_profile(void) {
    char roaming[MAX_PATH], profile[MAX_PATH];
    DWORD n = GetEnvironmentVariableA("APPDATA",roaming,sizeof roaming);
    if(!n || n>=sizeof roaming) return 30;
    char *end = strrchr(roaming,'\\');
    if(!end) return 30;
    *end = 0;
    const char *directories[] = {"LocalLow","HTC Corporation","SR_Config"};
    for(int i=0;i<3;i++) {
        if(snprintf(profile,sizeof profile,"%s\\%s",roaming,directories[i])>=(int)sizeof profile) return 30;
        if(!CreateDirectoryA(profile,NULL) && GetLastError()!=ERROR_ALREADY_EXISTS) return 30;
        strcpy(roaming,profile);
    }
    if(snprintf(profile,sizeof profile,"%s\\SRanipalConfig.ini",roaming)>=(int)sizeof profile ||
       !WritePrivateProfileStringA("UserConfig","EnableEyeTracking","1",profile)) return 30;
    return 0;
}

static int check_calibration(HMODULE sdk) {
    if(enable_eye_tracking_in_test_profile()) return 30;
    int (WINAPI *init)(int *) = (void *)GetProcAddress(sdk,"EyeCalibration_Initial");
    int words[2] = {0};
    if(!init) return 30;
    int unavailable = init(words);
    printf("SDK calibration initial in isolated Wine prefix %d\n",unavailable);
    if(unavailable!=1025) return 31;
    HMODULE client = GetModuleHandleA("ViveSR_Client.dll");
    int (WINAPI *module)(int,int *) = (void *)GetProcAddress(client,"ViveSR_CreateModule");
    int (WINAPI *get)(int,int,void *,int *) = (void *)GetProcAddress(client,"ViveSR_GetParameterStruct");
    int (WINAPI *set)(int,int,const void *,int) = (void *)GetProcAddress(client,"ViveSR_SetParameterStruct");
    int camera, size = 0;
    if(!module || !get || !set || module(11,&camera)) return 32;
    if(get(camera,4,words,&size)!=1025 || get(camera,4,words,&size) || words[0]<=0) return 33;
    struct { int handle; float vector[3]; } command = {words[0], {0,0,0}};
    if(set(camera,6,&command,4)!=13) return 34;
    const int properties[] = {7,8,9,10,10,11,12};
    for(unsigned i=0;i<sizeof properties/sizeof properties[0];i++) {
        int property = properties[i];
        command.vector[0] = property==7 ? .0625f : .25f;
        command.vector[1] = -.5f;
        command.vector[2] = 1.f;
        int length = property==7 || property==10 ? sizeof command : sizeof command.handle;
        int expected = i==3 ? 1026 : 0;
        if(set(camera,property,&command,length) || set(camera,6,&command,4)!=expected) return 35;
        if(set(camera,6,&command,4)!=13) return 36;
    }
    printf("ViveSR calibration properties 7 through 12, rejected point (1026), resubmission and result consumption matched\n");
    return set(camera,5,&command,4);
}

static HANDLE callback_ready;
static void WINAPI receive_eye(SREyeDataV2 *sample) {
    if(sample && sample->frame_sequence==725 && sample->timestamp==917 &&
       sample->verbose.left.direction.x==.375f && sample->no_user==1) SetEvent(callback_ready);
}

static int check_eye_callback(HMODULE sdk) {
    int (WINAPI *add)(void *) = (void *)GetProcAddress(sdk,"RegisterEyeDataCallback_v2");
    int (WINAPI *remove)(void *) = (void *)GetProcAddress(sdk,"UnregisterEyeDataCallback_v2");
    callback_ready = CreateEventA(NULL,TRUE,FALSE,NULL);
    if(!add || !remove || !callback_ready || add(receive_eye)) return 51;
    DWORD received = WaitForSingleObject(callback_ready,3000);
    int rc = remove(receive_eye);
    CloseHandle(callback_ready);
    printf("eye_v2_callback wait %lu unregister %d\n",(unsigned long)received,rc);
    return received==WAIT_OBJECT_0 && !rc ? 0 : 52;
}

/* Private hosted-publication probe. The producer tags each result with its
 * timestamp. Two results deliberately share one SDK sequence number. */
static int notify_producer(const char *name) {
    FILE *file = fopen(name, "wb");
    return file && fclose(file) == 0;
}

/* Compare the original client's callback bytes to its synchronous getters.
 * The Linux fixture holds one complete camera/prediction output per module. */
static unsigned char module_expected[320248];
static size_t module_bytes;
static HANDLE module_arrived;
static LONG module_mismatch;

static void WINAPI compare_module_output(const unsigned char *payload) {
    if(memcmp(payload,module_expected,module_bytes)) InterlockedExchange(&module_mismatch,1);
    SetEvent(module_arrived);
}

static int check_hosted_modules(void) {
    HMODULE client = GetModuleHandleA("ViveSR_Client.dll");
    int (WINAPI *create)(int,int *) = (void *)GetProcAddress(client,"ViveSR_CreateModule");
    int (WINAPI *initialize)(int) = (void *)GetProcAddress(client,"ViveSR_InitialModule");
    int (WINAPI *start)(int) = (void *)GetProcAddress(client,"ViveSR_StartModule");
    int (WINAPI *link_modules)(int,int,int) = (void *)GetProcAddress(client,"ViveSR_LinkModule");
    int (WINAPI *read_fields)(int,DataDescriptor *,int) = (void *)GetProcAddress(client,"ViveSR_GetMultiData");
    int (WINAPI *subscribe)(int,int,void *) = (void *)GetProcAddress(client,"ViveSR_RegisterCallback");
    int (WINAPI *unsubscribe)(int,int,void *) = (void *)GetProcAddress(client,"ViveSR_UnregisterCallback");
    if(!create || !initialize || !start || !link_modules || !read_fields || !subscribe || !unsubscribe)
        return 70;
    const int kinds[] = {9,10,15,11,12,14};
    const size_t sizes[][4] = {{320000,4,4,0},{108,320000,4,4},{240,320000,4,4},
                              {20000,4,4,200},{24,20000,4,4},{120,20000,4,4}};
    int ids[6];
    for(int i=0;i<6;i++) {
        if(create(kinds[i],&ids[i]) || initialize(ids[i]) || start(ids[i])) return 71;
        if(i%3 && link_modules(ids[i-i%3],ids[i],1)) return 72;
    }
    if(!notify_producer("send-modules")) return 73;
    DWORD deadline = GetTickCount() + 5000;
    while(GetFileAttributesA("modules-ready")==INVALID_FILE_ATTRIBUTES) {
        if((LONG)(deadline-GetTickCount())<=0) return 74;
        Sleep(5);
    }
    module_arrived = CreateEventA(NULL,TRUE,FALSE,NULL);
    if(!module_arrived) return 75;
    for(int i=0;i<6;i++) {
        int count = sizes[i][3] ? 4 : 3;
        DataDescriptor fields[4] = {0};
        module_bytes = 0;
        for(int j=0;j<count;j++) {
            fields[j].field = j;
            fields[j].buffer = module_expected+module_bytes;
            module_bytes += sizes[i][j];
        }
        if(module_bytes>sizeof module_expected || read_fields(ids[i],fields,count)) return 76;
        int image_field = i%3 ? 1 : 0;
        const unsigned char *pixels = fields[image_field].buffer;
        for(size_t j=0;j<sizes[i][image_field];j++) {
            if(pixels[j]!=(unsigned char)(j*(i<3 ? 3 : 5)+7)) return 77;
        }
        ResetEvent(module_arrived);
        InterlockedExchange(&module_mismatch,0);
        if(subscribe(ids[i],0,compare_module_output)) return 78;
        DWORD received = WaitForSingleObject(module_arrived,3000);
        if(unsubscribe(ids[i],0,compare_module_output) || received!=WAIT_OBJECT_0 || module_mismatch)
            return 79;
        printf("module %d matched %lu callback bytes\n",kinds[i],(unsigned long)module_bytes);
    }
    CloseHandle(module_arrived);
    return 0;
}

static const int burst_sequences[] = {700, 701, 702, 702, 703, 704, 705, 706};
enum { burst_size = sizeof burst_sequences / sizeof burst_sequences[0] };
static HANDLE burst_warm, burst_done;
static LONG burst_count, burst_failed;

static void check_burst_sample(int sequence, int stamp, float gaze) {
    if(sequence == 100) {
        SetEvent(burst_warm);
        return;
    }
    LONG i = InterlockedIncrement(&burst_count) - 1;
    if(i >= burst_size || sequence != burst_sequences[i] || stamp != 1000+i || gaze != i/16.f)
        InterlockedExchange(&burst_failed, 1);
    if(i+1 >= burst_size) SetEvent(burst_done);
}
static void WINAPI burst_v1(SREyeData *s) {
    if(s) check_burst_sample(s->frame_sequence, s->timestamp, s->verbose.left.direction.x);
}
static void WINAPI burst_v2(SREyeDataV2 *s) {
    if(s) check_burst_sample(s->frame_sequence, s->timestamp, s->verbose.left.direction.x);
}
static int check_hosted_burst(HMODULE sdk, int version) {
    int (WINAPI *initial)(int,void *) = (void *)GetProcAddress(sdk,"Initial");
    int (WINAPI *release)(int) = (void *)GetProcAddress(sdk,"Release");
    int (WINAPI *add)(void *) = (void *)GetProcAddress(sdk,"RegisterEyeDataCallback");
    int (WINAPI *add_v2)(void *) = (void *)GetProcAddress(sdk,"RegisterEyeDataCallback_v2");
    int (WINAPI *remove)(void *) = (void *)GetProcAddress(sdk,"UnregisterEyeDataCallback");
    int (WINAPI *remove_v2)(void *) = (void *)GetProcAddress(sdk,"UnregisterEyeDataCallback_v2");
    if(!initial || !release || !add || !add_v2 || !remove || !remove_v2) return 61;
    burst_warm = CreateEventA(NULL,TRUE,FALSE,NULL);
    burst_done = CreateEventA(NULL,TRUE,FALSE,NULL);
    if(!burst_warm || !burst_done) return 62;
    /* Both public registration functions use the camera from this eye
     * initialization. v1 and v2 are tested in separate client processes. */
    if(initial(2,NULL) || (version ? add_v2(burst_v2) : add(burst_v1))) return 63;
    printf("registered v%d\n", version+1);
    fflush(stdout);
    if(!notify_producer("registered") || WaitForSingleObject(burst_warm,5000)!=WAIT_OBJECT_0) return 64;
    if(!notify_producer("send-burst")) return 65;
    DWORD received = WaitForSingleObject(burst_done,5000);
    int status = version ? remove_v2(burst_v2) : remove(burst_v1);
    printf("v%d=%ld mismatches=%ld unregister=%d\n",
           version+1, (long)burst_count, (long)burst_failed, status);
    CloseHandle(burst_warm);
    CloseHandle(burst_done);
    if(received!=WAIT_OBJECT_0 || burst_failed || burst_count!=burst_size || status) return 66;
    return release(2);
}

static int lifecycle_status(const char *operation, int actual, int expected) {
    printf("lifecycle %s %d\n", operation, actual);
    return actual == expected;
}

static int check_module_lifecycle(void) {
    HMODULE client = GetModuleHandleA("ViveSR_Client.dll");
    int (WINAPI *create)(int,int *) = (void *)GetProcAddress(client,"ViveSR_CreateModule");
    int (WINAPI *initialize)(int) = (void *)GetProcAddress(client,"ViveSR_InitialModule");
    int (WINAPI *start)(int) = (void *)GetProcAddress(client,"ViveSR_StartModule");
    int (WINAPI *stop)(int) = (void *)GetProcAddress(client,"ViveSR_StopModule");
    int (WINAPI *release)(int) = (void *)GetProcAddress(client,"ViveSR_ReleaseModule");
    int (WINAPI *destroy)(int) = (void *)GetProcAddress(client,"ViveSR_DestroyModule");
    int (WINAPI *link_modules)(int,int,int) = (void *)GetProcAddress(client,"ViveSR_LinkModule");
    int (WINAPI *destroy_context)(void) = (void *)GetProcAddress(client,"ViveSR_DestroyContext");
    if(!create || !initialize || !start || !stop || !release || !destroy || !link_modules || !destroy_context)
        return 80;
    int camera = -1, predictor = -1;
    if(!lifecycle_status("create_camera",create(11,&camera),0) ||
       !lifecycle_status("create_predictor",create(14,&predictor),0) ||
       camera < 0 || predictor < 0 || camera == predictor) return 81;
    if(!lifecycle_status("release_created",release(camera),1021) ||
       !lifecycle_status("init_camera",initialize(camera),0) ||
       !lifecycle_status("init_predictor",initialize(predictor),0) ||
       !lifecycle_status("start_camera",start(camera),0) ||
       !lifecycle_status("start_predictor",start(predictor),0) ||
       !lifecycle_status("link",link_modules(camera,predictor,1),0) ||
       !lifecycle_status("unlink",link_modules(camera,predictor,-1),0)) return 82;
    if(!lifecycle_status("stop_camera",stop(camera),0) ||
       !lifecycle_status("release_stopped",release(camera),0) ||
       !lifecycle_status("release_again",release(camera),0) ||
       !lifecycle_status("reinit",initialize(camera),0) ||
       !lifecycle_status("destroy_camera",destroy(camera),0) ||
       !lifecycle_status("destroy_stale",destroy(camera),1011)) return 83;
    // Leave the running predictor in the registry to verify global teardown.
    if(!lifecycle_status("destroy_context",destroy_context(),0) ||
       !lifecycle_status("destroy_context_again",destroy_context(),0)) return 84;
    return 0;
}

/* Read binary64 bit patterns as hex to preserve signed zero and NaN payloads
 * across the probe's stdin. Compare the reports with the camera reference. */
static int check_gaze_parameters(HMODULE sdk, int version) {
    int (WINAPI *initial)(int,void *) = (void *)GetProcAddress(sdk,"Initial");
    int (WINAPI *release)(int) = (void *)GetProcAddress(sdk,"Release");
    int (WINAPI *get)(SREyeParameter *) = (void *)GetProcAddress(sdk,"GetEyeParameter");
    int (WINAPI *set)(SREyeParameter) = (void *)GetProcAddress(sdk,"SetEyeParameter");
    int (WINAPI *calibration_needed)(unsigned char *) = (void *)GetProcAddress(sdk,"IsUserNeedCalibration");
    if(!initial || !release || !get || !set || !calibration_needed) return 1;
    int status = initial(version,NULL);
    printf("gaze initial %d\n",status);
    if(status) return 1;
    SREyeParameter value = {-77.0};
    status = get(&value);
    unsigned long long bits;
    _Static_assert(sizeof bits == sizeof value.sensitive_factor,"binary64 parameter");
    memcpy(&bits,&value.sensitive_factor,sizeof bits);
    printf("gaze default %d %016llx\n",status,bits);
    unsigned char needed = 123;
    status = calibration_needed(&needed);
    printf("gaze calibration-needed %d %u\n",status,(unsigned)needed);
    while(scanf("%llx",&bits)==1) {
        memcpy(&value.sensitive_factor,&bits,sizeof bits);
        int written = set(value);
        value.sensitive_factor = -77.0;
        int read = get(&value);
        memcpy(&bits,&value.sensitive_factor,sizeof bits);
        printf("gaze set-get %d %d %016llx\n",written,read,bits);
    }
    status = release(version);
    printf("gaze release %d\n",status);
    return status != 0;
}

/* Calibrate the simulated producer through the SDK's public camera calls. */
static int check_device_calibration(HMODULE sdk) {
    int (WINAPI *initial)(int,void *) = (void *)GetProcAddress(sdk,"Initial");
    int (WINAPI *release)(int) = (void *)GetProcAddress(sdk,"Release");
    int (WINAPI *acquire)(int *) = (void *)GetProcAddress(sdk,"EyeCalibration_Initial");
    int (WINAPI *close_handle)(int) = (void *)GetProcAddress(sdk,"EyeCalibration_Release");
    int (WINAPI *send)(int,int,const void *,int) = (void *)GetProcAddress(sdk,"EyeCalibration_SendCommand");
    unsigned char (WINAPI *result)(int,int *) = (void *)GetProcAddress(sdk,"EyeCalibration_GetLastCommandError");
    if(!initial || !release || !acquire || !close_handle || !send || !result ||
       enable_eye_tracking_in_test_profile() || initial(2,NULL)) return 90;
    int handle = -3;
    if(!notify_producer("before-calibration-acquire")) return 91;
    int status = acquire(&handle);
    if(!notify_producer("after-calibration-acquire")) return 91;
    printf("device calibration acquire %d %d\n",status,handle);
    /* Record the public entry point's status. If it reports no calibration
     * handle, exercise the same camera properties through the original client. */
    int camera = -1;
    HMODULE client = GetModuleHandleA("ViveSR_Client.dll");
    int (WINAPI *module)(int,int *) = (void *)GetProcAddress(client,"ViveSR_CreateModule");
    int (WINAPI *get)(int,int,void *,int *) = (void *)GetProcAddress(client,"ViveSR_GetParameterStruct");
    int (WINAPI *set)(int,int,const void *,int) = (void *)GetProcAddress(client,"ViveSR_SetParameterStruct");
    if(status == 1025) {
        int words[2] = {0}, size = 0;
        if(!module || !get || !set || module(11,&camera) || get(camera,4,words,&size)) return 91;
        handle = words[0];
    } else if(status) return 91;
    if(handle <= 0) return 91;
    printf("device calibration path %s\n", camera < 0 ? "SRanipal" : "ViveSR_Client");
    const int properties[] = {7,8,9,10,10,11,12};
    struct { int handle; float values[3]; } command = {handle,{0,-.5f,1.f}};
    for(unsigned i=0;i<sizeof properties/sizeof properties[0];i++) {
        int property = properties[i], error = -3;
        command.values[0] = property == 7 ? .0625f : .25f;
        int has_payload = property == 7 || property == 10;
        if(camera < 0)
            status = send(handle,property,has_payload ? command.values : NULL,has_payload ? sizeof command.values : 0);
        else
            status = set(camera,property,&command,has_payload ? sizeof command : sizeof handle);
        if(status) {
            printf("device calibration send %d %d\n",property,status);
            return 92;
        }
        int received = 0;
        for(int poll = 0;poll < 200 && !received;poll++) {
            if(camera < 0) received = result(handle,&error);
            else {
                error = set(camera,6,&handle,sizeof handle);
                received = error != 13;
            }
            if(!received) Sleep(5);
        }
        printf("device calibration result %d %d %d\n",property,received,error);
        if(!received || error != (i==3 ? 1026 : 0)) return 93;
        if(camera < 0) {
            if(result(handle,&error) || error != 13) return 94;
        } else if(set(camera,6,&handle,sizeof handle) != 13) return 94;
    }
    status = camera < 0 ? close_handle(handle) : set(camera,5,&handle,sizeof handle);
    printf("device calibration release %d\n",status);
    return status || release(2);
}

#include "windows_runtime_stereo.h"
#include "windows_runtime_scheduling.h"
#include "windows_lip_reacquisition.h"
#include "windows_lip_preview_lifetime.h"

int main(int argc, char **argv) {
    char program[MAX_PATH];
    DWORD length = GetModuleFileNameA(NULL,program,sizeof program);
    int burst = argc==4 && (!strcmp(argv[3],"--callback-v1") || !strcmp(argv[3],"--callback-v2"));
    int modules = argc==4 && !strcmp(argv[3],"--module-callbacks");
    int lifecycle = argc==4 && !strcmp(argv[3],"--module-lifecycle");
    int gaze = argc==4 && (!strcmp(argv[3],"--gaze-v1") || !strcmp(argv[3],"--gaze-v2"));
    int calibrate = argc==4 && !strcmp(argv[3],"--device-calibration");
    int scheduling = argc==4 && !strcmp(argv[3],"--stereo-scheduling");
    int stereo = scheduling || (argc==4 && (!strcmp(argv[3],"--stereo-public") || !strcmp(argv[3],"--stereo-modules")));
    int clock = argc==4 && !strcmp(argv[3],"--clock-sampler");
    int lip_sequence = argc==4 && (!strcmp(argv[3],"--lip-reacquisition") || !strcmp(argv[3],"--lip-preview-lifetime"));
    if(burst || modules || calibrate || clock || stereo) setvbuf(stdout, NULL, _IONBF, 0);
    if((argc!=3 && !burst && !modules && !lifecycle && !gaze && !calibrate && !clock && !stereo && !lip_sequence) || !length || length>=sizeof program ||
       !configure(HKEY_CURRENT_USER,program,argv+1) || !configure(HKEY_LOCAL_MACHINE,program,argv+1)) return 2;
    HMODULE sdk = LoadLibraryA(".\\SRanipal.dll");
    if(!sdk) return 3;
    int (WINAPI *create)(void) = (void *)GetProcAddress(sdk,"CreateRuntimeConnection");
    int (WINAPI *initial)(int,void *) = (void *)GetProcAddress(sdk,"Initial");
    int (WINAPI *status)(int,int *) = (void *)GetProcAddress(sdk,"GetStatus");
    int (WINAPI *release)(int) = (void *)GetProcAddress(sdk,"Release");
    if(!create || !initial || !status || !release) return 4;
    /* The portable facial recorder goes directly through Initial. */
    if(lip_sequence && !strcmp(argv[3],"--lip-preview-lifetime")) return lip_preview_lifetime(sdk);
    int context = create();
    if(!clock && !stereo) printf("context %d\n",context);
    if(context) { if(stereo) fprintf(stderr,"original Windows context status %d\n",context); return 5; }
    if(lip_sequence) return lip_reacquisition(sdk);
    if(scheduling) return scheduled_modules();
    if(stereo) return !strcmp(argv[3],"--stereo-public") ? stereo_public(sdk) : stereo_modules();
    if(clock) {
        int (WINAPI *sync)(void) = (void *)GetProcAddress(sdk,"SRanipal_UpdateTimeSync");
        int (WINAPI *get_time)(int64_t *) = (void *)GetProcAddress(sdk,"SRanipal_GetSystemTime");
        char command[32];
        if(!sync || !get_time) return 6;
        puts("\"ready\"");
        while(scanf("%31s",command)==1) {
            int result;
            if(!strcmp(command,"initialize")) result = initial(2,NULL);
            else if(!strcmp(command,"sync")) result = sync();
            else if(!strcmp(command,"clock")) {
                int64_t value = -99;
                result = get_time(&value);
                printf("[%d,%lld]\n",result,(long long)value);
                continue;
            }
            else if(!strcmp(command,"release")) result = release(2);
            else return 7;
            printf("%d\n",result);
        }
        return 0;
    }
    if(lifecycle) return check_module_lifecycle();
    if(calibrate) return check_device_calibration(sdk);
    if(gaze) return check_gaze_parameters(sdk,!strcmp(argv[3],"--gaze-v1") ? 0 : 2);
    if(modules) return check_hosted_modules();
    if(burst) return check_hosted_burst(sdk, !strcmp(argv[3],"--callback-v2"));
    int init = initial(3,NULL);
    printf("lip_v2_initial %d\n",init);
    if(init) return 6;
    int state = -1;
    int rc = status(1,&state);
    printf("lip_status %d %d\n",rc,state);
    int (WINAPI *get_lip)(SRLipDataV2 *) = (void *)GetProcAddress(sdk,"GetLipData_v2");
    SRLipDataV2 lip = {0};
    if(!get_lip) return 7;
    static unsigned char pixels[320001];
    for(int read_number=1; read_number<=4; ++read_number) {
        if(read_number>=3) lip.image = pixels;
        pixels[320000] = 42;
        int result = get_lip(&lip);
        printf("lip_read_%d %d\n",read_number,result);
        if(read_number==1 || read_number==3) {
            if(result!=13) return 8;
            continue;
        }
        if(result || lip.frame!=read_number || lip.time!=read_number*11) return 9;
        for(int i=0; i<60; ++i) if(lip.weights[i]!=i/64.0f) return 10;
        if(read_number==4) {
            for(int i=0; i<320000; ++i) if(pixels[i]!=(unsigned char)i) return 11;
            if(pixels[320000]!=42) return 12;
        }
    }
    int cleanup = release(3);
    printf("lip_v2_release %d\n",cleanup);
    if(rc || cleanup || state!=2) return 13;
    int (WINAPI *get_eye)(SREyeDataV2 *) = (void *)GetProcAddress(sdk,"GetEyeData_v2");
    int eye_init = initial(2,NULL);
    printf("eye_v2_initial %d\n", eye_init);
    if(!get_eye || eye_init) return 14;
    int (WINAPI *get_parameter)(SREyeParameter *) = (void *)GetProcAddress(sdk,"GetEyeParameter");
    int (WINAPI *set_parameter)(SREyeParameter) = (void *)GetProcAddress(sdk,"SetEyeParameter");
    int (WINAPI *need_calibration)(unsigned char *) = (void *)GetProcAddress(sdk,"IsUserNeedCalibration");
    int (WINAPI *get_time)(int64_t *) = (void *)GetProcAddress(sdk,"SRanipal_GetSystemTime");
    if(!get_parameter || !set_parameter || !need_calibration || !get_time) return 37;
    SREyeParameter parameter = {0};
    unsigned char needed = 0;
    if(need_calibration(&needed)!=13 || get_parameter(&parameter) || parameter.sensitive_factor!=.007) return 38;
    parameter.sensitive_factor = .5;
    if(set_parameter(parameter)) return 39;
    parameter.sensitive_factor = 0;
    if(get_parameter(&parameter) || parameter.sensitive_factor!=.5) return 40;
    SREyeDataV2 eye = {0};
    eye.left_expression.wide = 0.75f;
    int eye_read = get_eye(&eye);
    printf("eye_v2_read %d sequence %d time %d gaze_x %f\n", eye_read, eye.frame_sequence,
           eye.timestamp, eye.verbose.left.direction.x);
    if(eye_read || eye.frame_sequence!=37 || eye.timestamp!=159 ||
       eye.verbose.left.direction.x!=0.25f || eye.left_expression.wide!=0.75f) return 15;
    if(need_calibration(&needed) || needed || get_eye(&eye) || eye.frame_sequence!=38 || eye.timestamp!=160) return 41;
    float filtered = eye.verbose.left.direction.x;
    if(!(filtered>.25f && filtered<.75f) || need_calibration(&needed) || !needed) return 42;
    parameter.sensitive_factor = 1;
    if(set_parameter(parameter) || get_eye(&eye) || eye.frame_sequence!=39 || eye.timestamp!=161 || eye.verbose.left.direction.x!=.25f) return 43;
    uint64_t nan_bits = UINT64_C(0x7ff8000000000042);
    memcpy(&parameter.sensitive_factor, &nan_bits, sizeof nan_bits);
    if(set_parameter(parameter)) return 43;
    parameter.sensitive_factor = 0;
    if(get_parameter(&parameter) || memcmp(&parameter.sensitive_factor, &nan_bits, sizeof nan_bits)) return 43;
    printf("eye sensitivity quiet NaN round-tripped with its binary64 payload\n");
    int64_t micros = 0;
    if(get_time(&micros) || micros!=0x123456789aLL) return 44;
    printf("eye split reads matched sample sequences 37..39 and timestamps 159..161 during replacement\n");
    printf("eye sensitivity 0.5 filtered gaze step to %.8f; sensitivity 1 returned %.2f\n",
           filtered,eye.verbose.left.direction.x);
    printf("calibration-needed status unavailable, false, true; camera clock %lld us\n",(long long)micros);
    int (WINAPI *update_sync)(void) = (void *)GetProcAddress(sdk,"SRanipal_UpdateTimeSync");
    if(!update_sync) return 60;
    int exhausted = update_sync();
    int recovered = update_sync();
    printf("clock sync exhausted %d recovered %d\n",exhausted,recovered);
    if(exhausted!=-1 || recovered!=0) return 61;
    HMODULE transport = GetModuleHandleA("ViveSR_Client.dll");
    int (WINAPI *get_module)(int,int *) = (void *)GetProcAddress(transport,"ViveSR_CreateModule");
    int (WINAPI *set_bool)(int,int,unsigned char) = (void *)GetProcAddress(transport,"ViveSR_SetParameterBool");
    int clock_camera;
    if(!get_module || !set_bool || get_module(11,&clock_camera) || set_bool(clock_camera,15,0)) return 62;
    printf("direct camera property 15 also synchronized with a zero Boolean payload\n");
    int delivery = check_eye_callback(sdk);
    if(delivery) return delivery;
    int calibration = check_calibration(sdk);
    if(calibration) return calibration;
    if(release(2)) return 22;
    int legacy = check_eye_prediction(12);
    if(legacy) return legacy;
    int prediction = check_eye_prediction(14);
    if(prediction) return prediction;
    int (WINAPI *get_legacy_lip)(SRLipData *) = (void *)GetProcAddress(sdk,"GetLipData");
    if(!get_legacy_lip || initial(1,NULL)) return 25;
    SRLipData face = {0};
    face.image = pixels;
    memset(pixels,0,sizeof pixels);
    pixels[320000] = 42;
    int face_read = get_legacy_lip(&face);
    if(face_read || face.frame!=77 || face.time!=881) return 26;
    for(int i=0;i<27;i++) if(face.weights[i]!=(26-i)/32.0f) return 27;
    for(int i=0;i<320000;i++) if(pixels[i]!=(unsigned char)(255-i)) return 28;
    if(pixels[320000]!=42) return 29;
    printf("lip_v1 matched 27 weights, sequence, timestamp and 320000 preview bytes\n");
    if(initial(3,NULL)) return 45;
    FILE *received = fopen("facial-readback.bin","wb");
    if(!received) return 46;
    for(int i=0;i<3;i++) {
        if(get_legacy_lip(&face) || face.frame!=i+29 || face.time!=2000+17*i ||
           fwrite(face.weights,sizeof face.weights,1,received)!=1 ||
           fwrite(pixels,320000,1,received)!=1) return 47;
        memset(pixels,0,sizeof pixels-1);
        if(get_lip(&lip) || lip.frame!=face.frame || lip.time!=face.time ||
           fwrite(lip.weights,sizeof lip.weights,1,received)!=1 ||
           fwrite(pixels,320000,1,received)!=1 || pixels[320000]!=42) return 48;
    }
    if(fclose(received)) return 49;
    const int face_modules[] = {9,10,15};
    for(int i=0;i<3;i++) {
        int status = check_face_subscription(face_modules[i]);
        if(status) return status;
    }
    if(release(3)) return 49;
    printf("three dual-version facial frames and previews read from the Linux inference pipeline\n");
    return release(1);
}
