/* Test-only probe. Call the public SDK in a fresh process before Initial. */
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#ifdef PROBE_WINDOWS
#include <windows.h>
#define SDK_CALL WINAPI
#define SYMBOL(name) GetProcAddress(module, name)
#else
#include <dlfcn.h>
#define SDK_CALL
#define SYMBOL(name) dlsym(module, name)
#endif
#include "../native/sranipal_linux.h"

static void SDK_CALL unused_callback(void *frame) { (void)frame; }

int main(int argc, char **argv) {
    if(argc != 2) return 2;
#ifdef PROBE_WINDOWS
    HMODULE module = LoadLibraryA(argv[1]);
#else
    void *module = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
#endif
    if(!module) return 3;
    union {
        SREyeData eye;
        SREyeDataV2 eye2;
        SRLipData lip;
        SRLipDataV2 lip2;
        int64_t time;
        SREyeParameter parameter;
        uint8_t needed;
    } output, before;
    const char *names[] = {"GetEyeData", "GetEyeData_v2", "GetLipData", "GetLipData_v2",
                           "GetEyeParameter", "IsUserNeedCalibration", "SRanipal_GetSystemTime"};
    for(unsigned i=0; i<sizeof(names)/sizeof(names[0]); ++i) {
        int32_t (SDK_CALL *query)(void *) = (void *)SYMBOL(names[i]);
        if(!query) return 4;
        memset(&output, 0x55, sizeof(output));
        if(i == 2 || i == 3) output.lip.image = NULL;
        memcpy(&before, &output, sizeof(output));
        int32_t rc = query(&output);
        printf("%s %d", names[i], (int)rc);
        for(size_t j=0; j<sizeof(output); ++j) {
            unsigned char value = ((unsigned char *)&output)[j];
            if(value != ((unsigned char *)&before)[j]) printf(" %zu=%u", j, (unsigned)value);
        }
        printf("\n");
    }
    int32_t (SDK_CALL *status)(int32_t,int32_t *) = (void *)SYMBOL("GetStatus");
    if(!status) return 4;
    for(int i=0;i<4;i++) {
        int32_t value = 0x55555555;
        int32_t rc = status(i, &value);
        printf("GetStatus_%d %d %d\n", i, (int)rc, (int)value);
    }
    int32_t (SDK_CALL *set_parameter)(SREyeParameter) = (void *)SYMBOL("SetEyeParameter");
    int32_t (SDK_CALL *sync_clock)(void) = (void *)SYMBOL("SRanipal_UpdateTimeSync");
    int32_t (SDK_CALL *eye_image)(SREyeData *, void **, float **) = (void *)SYMBOL("GetEyeDataAndImage");
    if(!set_parameter || !sync_clock || !eye_image) return 4;
    const double sensitivity[] = {-0.5, 0.0, 0.5, 1.0, 1.5};
    for(unsigned i=0; i<sizeof(sensitivity)/sizeof(sensitivity[0]); ++i) {
        SREyeParameter parameter = {sensitivity[i]};
        printf("SetEyeParameter_%.1f %d\n", sensitivity[i], (int)set_parameter(parameter));
    }
    printf("GetStatus_null %d\n", (int)status(0, NULL));
    printf("UpdateTimeSync %d\n", (int)sync_clock());
    SREyeData eye, original_eye;
    memset(&eye, 0x55, sizeof eye);
    memcpy(&original_eye, &eye, sizeof eye);
    void *image = NULL;
    float *values = NULL;
    int32_t image_rc = eye_image(&eye, &image, &values);
    printf("GetEyeDataAndImage %d eye_changed=%d image_supplied=%d values_supplied=%d\n",
           (int)image_rc, memcmp(&eye,&original_eye,sizeof eye)!=0, image!=NULL, values!=NULL);
    const char *callbacks[] = {"UnregisterEyeDataCallback", "RegisterEyeDataCallback",
                               "UnregisterEyeDataCallback_v2", "RegisterEyeDataCallback_v2"};
    for(unsigned i=0;i<sizeof(callbacks)/sizeof(callbacks[0]);i++) {
        int32_t (SDK_CALL *change)(void (SDK_CALL *)(void *)) = (void *)SYMBOL(callbacks[i]);
        if(!change) return 4;
        printf("%s %d\n", callbacks[i], (int)change(unused_callback));
        printf("%s_null %d\n", callbacks[i], (int)change(NULL));
    }
    int32_t (SDK_CALL *cal_release)(int32_t) = (void *)SYMBOL("EyeCalibration_Release");
    int32_t (SDK_CALL *cal_command)(int32_t,int32_t,const void *,int32_t) =
        (void *)SYMBOL("EyeCalibration_SendCommand");
    uint8_t (SDK_CALL *cal_result)(int32_t,int32_t *) = (void *)SYMBOL("EyeCalibration_GetLastCommandError");
    if(!cal_release || !cal_command || !cal_result) return 4;
    int32_t cal_error = 0x55555555;
    printf("EyeCalibration_Release %d\n", (int)cal_release(1));
    printf("EyeCalibration_SendCommand %d\n", (int)cal_command(1, 8, NULL, 0));
    int available = cal_result(1, &cal_error);
    printf("EyeCalibration_GetLastCommandError %d %d\n", available, (int)cal_error);
    int32_t (SDK_CALL *release)(int32_t) = (void *)SYMBOL("Release");
    if(!release) return 4;
    for(int i=-1;i<=8;i++)
        printf("Release_%d %d\n", i, (int)release(i));
    return 0;
}
