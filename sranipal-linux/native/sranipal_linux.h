#ifndef SRANIPAL_LINUX_H
#define SRANIPAL_LINUX_H
#include <stdint.h>
/* Native x86-64 layout used by the VRCFT SRanipal module. */
typedef struct { float x,y,z; } SRVector3;
typedef struct { float x,y; } SRVector2;
typedef struct {
    uint64_t validity;
    SRVector3 origin_mm, direction;
    float pupil_diameter_mm, openness;
    SRVector2 pupil_position;
} SRSingleEye;
typedef struct { SRSingleEye eye; uint8_t convergence_valid; float convergence_mm; } SRCombinedEye;
typedef struct { int32_t count, items[10]; } SRImprovements;
typedef struct { SRSingleEye left,right; SRCombinedEye combined; SRImprovements improvements; } SRVerbose;
typedef struct { float wide,squeeze,frown; } SRExpression;
typedef struct { double sensitive_factor; } SREyeParameter;
typedef struct {
    uint8_t no_user;
    int32_t frame_sequence,timestamp;
    SRVerbose verbose;
} SREyeData;
typedef struct {
    uint8_t no_user;
    int32_t frame_sequence,timestamp;
    SRVerbose verbose;
    SRExpression left_expression,right_expression;
} SREyeDataV2;
typedef struct { int32_t frame,time; void *image; float weights[60]; } SRLipDataV2;
typedef struct { int32_t frame,time; void *image; float weights[27]; } SRLipData;
typedef void (*SREyeCallback)(void *data);
/* Selectors for Initial and Release. GetStatus uses the eye (0) or lip (1) family. */
enum { SR_EYE_V1=0, SR_LIP_V1=1, SR_EYE_V2=2, SR_LIP_V2=3, SR_FACIAL_DRIVER=4 };
/* Masks for SRSingleEye.validity; each field is independently valid. */
enum {
    SR_VALID_GAZE_ORIGIN=1u<<0, SR_VALID_GAZE_DIRECTION=1u<<1,
    SR_VALID_PUPIL_DIAMETER=1u<<2, SR_VALID_EYE_OPENNESS=1u<<3,
    SR_VALID_PUPIL_POSITION=1u<<4
};
/* Public expression indices in SRLipDataV2.weights. Keep all 60 floats in the ABI. */
enum SRLipShapeV2 {
    SR_LIP_V2_JAW_RIGHT=0, SR_LIP_V2_JAW_LEFT=1, SR_LIP_V2_JAW_FORWARD=2, SR_LIP_V2_JAW_OPEN=3,
    SR_LIP_V2_MOUTH_APE_SHAPE=4, SR_LIP_V2_MOUTH_UPPER_RIGHT=5, SR_LIP_V2_MOUTH_UPPER_LEFT=6,
    SR_LIP_V2_MOUTH_LOWER_RIGHT=7, SR_LIP_V2_MOUTH_LOWER_LEFT=8, SR_LIP_V2_MOUTH_UPPER_OVERTURN=9,
    SR_LIP_V2_MOUTH_LOWER_OVERTURN=10, SR_LIP_V2_MOUTH_POUT=11, SR_LIP_V2_MOUTH_SMILE_RIGHT=12,
    SR_LIP_V2_MOUTH_SMILE_LEFT=13, SR_LIP_V2_MOUTH_SAD_RIGHT=14, SR_LIP_V2_MOUTH_SAD_LEFT=15,
    SR_LIP_V2_CHEEK_PUFF_RIGHT=16, SR_LIP_V2_CHEEK_PUFF_LEFT=17, SR_LIP_V2_CHEEK_SUCK=18,
    SR_LIP_V2_MOUTH_UPPER_UP_RIGHT=19, SR_LIP_V2_MOUTH_UPPER_UP_LEFT=20,
    SR_LIP_V2_MOUTH_LOWER_DOWN_RIGHT=21, SR_LIP_V2_MOUTH_LOWER_DOWN_LEFT=22,
    SR_LIP_V2_MOUTH_UPPER_INSIDE=23, SR_LIP_V2_MOUTH_LOWER_INSIDE=24, SR_LIP_V2_MOUTH_LOWER_OVERLAY=25,
    SR_LIP_V2_TONGUE_LONG_STEP1=26, SR_LIP_V2_TONGUE_LEFT=27, SR_LIP_V2_TONGUE_RIGHT=28,
    SR_LIP_V2_TONGUE_UP=29, SR_LIP_V2_TONGUE_DOWN=30, SR_LIP_V2_TONGUE_ROLL=31,
    SR_LIP_V2_TONGUE_LONG_STEP2=32, SR_LIP_V2_TONGUE_UP_RIGHT_MORPH=33, SR_LIP_V2_TONGUE_UP_LEFT_MORPH=34,
    SR_LIP_V2_TONGUE_DOWN_RIGHT_MORPH=35, SR_LIP_V2_TONGUE_DOWN_LEFT_MORPH=36
};
enum { SR_WORK=0, SR_NOT_INITIAL=-2, SR_INVALID_INPUT=1, SR_DATA_NOT_FOUND=13,
       SR_NULL_POINTER=1004, SR_NOT_SUPPORTED=1018, SR_INVALID_CHANGE=1021, SR_DEVICE_NOT_FOUND=1023, SR_EYE_TRACKING_DISABLED=1034 };
enum { SR_STATUS_ERROR=0, SR_STATUS_IDLE=1, SR_STATUS_WORKING=2 };
#ifdef __cplusplus
extern "C" {
#endif

int32_t LaunchEyeCalibration(void *callback);
int32_t CreateRuntimeConnection(void);
int32_t SRanipalLinux_CreateModule(int32_t type, int32_t *id);
int32_t SRanipalLinux_ModuleCommand(int32_t command, int32_t id);
int32_t SRanipalLinux_SetEyePredictionBypass_v2(uint8_t enabled);
int32_t SRanipalLinux_SetLegacyEyePredictionBypass(uint8_t enabled);
int32_t SRanipalLinux_LinkModules(int32_t source, int32_t destination, int32_t mode);
int32_t SRanipalLinux_GetModuleInfo(int32_t id, unsigned char record[20]);
int32_t SRanipalLinux_DestroyRuntimeConnection(void);
int32_t Initial(int32_t type, void *config);
int32_t Release(int32_t type);
int32_t GetEyeData_v2(SREyeDataV2 *data);
int32_t GetEyeData(SREyeData *data);
int32_t GetEyeDataAndImage(SREyeData *data, void **image, float **values);
int32_t SRanipalLinux_GetEyeFrameWithPreview(SREyeDataV2 *data, void *image, int32_t size, int32_t *has_image);
int32_t SRanipalLinux_GetEyeFrameCapabilities(SREyeDataV2 *data, void *image, int32_t size, int32_t *has_image, int32_t *has_expression);
int32_t SRanipalLinux_GetEyePreview(void *image, int32_t size, int32_t *sequence, int32_t *timestamp);
int32_t SRanipalLinux_GetLipFrameWithPreview(SRLipDataV2 *data, void *image, int32_t size, int32_t *has_image);
int32_t SRanipalLinux_GetLipPreview(void *image, int32_t size, int32_t *sequence, int32_t *timestamp);
int32_t GetStatus(int32_t module, int32_t *status);
int32_t GetEyeParameter(SREyeParameter *value);
int32_t SetEyeParameter(SREyeParameter value);
int32_t IsUserNeedCalibration(uint8_t *needed);
int32_t EyeCalibration_Initial(int32_t *handle);
int32_t EyeCalibration_Release(int32_t handle);
int32_t EyeCalibration_SendCommand(int32_t handle,int32_t command,const void *payload,int32_t size);
uint8_t EyeCalibration_GetLastCommandError(int32_t handle,int32_t *error);
int32_t RegisterEyeDataCallback(SREyeCallback callback);
int32_t UnregisterEyeDataCallback(SREyeCallback callback);
int32_t RegisterEyeDataCallback_v2(SREyeCallback callback);
int32_t UnregisterEyeDataCallback_v2(SREyeCallback callback);
int32_t GetLipData_v2(SRLipDataV2 *data);
int32_t GetLipData(SRLipData *data);
int32_t SRanipal_GetSystemTime(int64_t *value);
int32_t SRanipal_UpdateTimeSync(void);
int32_t SRanipal_GetVersion(const char **value);
/* Use detected headset identity, then host identity or a fresh eye frame if needed. */
int32_t IsViveProEye(void);
#ifdef __cplusplus
}
#endif
#endif
