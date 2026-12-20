"""Independent SRanipal 1.3.1.1 eye expression numerical postprocessor.

Source EyePredictionModule.dll SHA256
3cb2946f09410441543b96e0d0c60cef413279d2781d8406d931c6bf06ff6d82:
initializer RVA10200, main RVAf8a0 and frown RVA11390 plus numeric helpers.
No vendor instructions/assets are loaded. No gaze or camera validity is
inferred. Camera history/timing, CNN inference and SDK projection are separate.
"""
import struct
import numpy as np
from .eye_filters import initialize_scalar, update_scalar

def initialize_eye_state(memory=None):
    """Translate initializer RVA10200..10cda, preserving untouched bytes.

    Fresh runtime state begins zeroed, as in the original allocation path.
    An explicit buffer supports checking exact initializer write boundaries.
    """
    if memory is None:
        memory=bytearray(0x360)
    if len(memory)!=0x360:
        raise ValueError('Eye state must contain 0x360 bytes')
    v=np.frombuffer(memory,dtype='<f4')
    memory[0]=0
    memory[4:0x48]=bytes(0x44)
    v[0x48//4:0x58//4]=.5
    v[0x58//4:0x70//4]=.1
    memory[0x70:0x80]=bytes(16)
    v[0x80//4:0x88//4]=.8
    for offset in range(0x88,0x248,0x20):
        memory[offset+0x1c]=0
    def put(offset,value,count=1):
        v[offset//4:offset//4+count]=value
    for offset,value,count in (
        (0x258,.001,1),(0x25c,0,1),(0x260,.5,4),(0x290,1,4),
        (0x2a0,.5,4),(0x2b0,20.5,2),(0x2b8,.5,2),
        (0x2c0,.001,2),(0x2c8,.05,2),(0x2d0,.25,2),
        (0x2e8,1,2),(0x2f0,20.5,2),(0x2f8,.5,2),
        (0x300,.001,2),(0x308,.25,2),(0x310,0,2),
        (0x320,0,2),(0x338,1,2),(0x340,20.5,2),
        (0x348,.5,2),(0x350,.001,2),(0x358,.25,2)):
        put(offset,value,count)
    memory[0x318]=0
    struct.pack_into('<I',memory,0x31c,0)
    for offset in range(0x88,0x248,0x20):
        initial,covariance,q,noise=.1,10,.001,.05
        if offset in (0x88,0xa8): initial,noise=.8,20.5
        elif offset in (0xc8,0xe8): initial,q=.8,.02
        elif offset in (0x108,0x128): initial,q=.5,.02
        elif offset in (0x1c8,0x1e8): covariance,q,noise=3,.02,20.5
        initialize_scalar(memory,offset,initial,covariance,q,noise)
    return memory

def presence(memory, raw_presence, threshold, left_origin_valid, right_origin_valid):
    """Translate the original bilateral presence gate and absence reset.

    Origin-valid flags must come from a real tracking source. The expression
    network cannot provide them. Caller owns the original 0x360-byte state.
    """
    if len(memory) != 0x360:
        raise ValueError('Eye state must contain 0x360 bytes')
    if type(left_origin_valid) is not bool or type(right_origin_valid) is not bool:
        raise ValueError('Supply explicit per-eye origin-validity booleans')
    present = bool(left_origin_valid or right_origin_valid or
                   np.float32(raw_presence) > np.float32(threshold))
    if not present:
        for offset in (0x58,0x5c,0x60,0x64):
            struct.pack_into('<f',memory,offset,.1)
        for offset in (0x148,0x208,0x168,0x228):
            memory[offset+0x1c]=0
            initialize_scalar(memory,offset,.1,10,.001,.05)
        for offset in (0x70,0x74):
            struct.pack_into('<I',memory,offset,0)
    value=np.float32(1 if present else 0)
    return value,value

def reset_after_absence(memory, filter_initial, peak_initial, baseline_initial, minimum_initial):
    """Translate RVA126d0; caller decides when sustained absence warrants reset.

    Returned ones are original internal expression values, not valid gaze.
    """
    if len(memory) != 0x360:
        raise ValueError('Eye state must contain 0x360 bytes')
    def put(offset,value):
        struct.pack_into('<f',memory,offset,value)
    for offset in (0x248,0x24c,0x250,0x254):
        put(offset,filter_initial)
    for offset in (0x80,0x84):
        put(offset,peak_initial)
    for offset in (0x310,0x314,0x2d8,0x2dc):
        put(offset,0)
    for index in range(4):
        put(0x48+4*index,baseline_initial)
        put(0x38+4*index,minimum_initial)
        put(0x290+4*index,1)
        put(0x270+4*index,.7)
    for offset in (0x2e8,0x2ec):
        put(offset,1)
    return np.float32(1),np.float32(1)

def update_peak_baseline(memory, output, eye_index):
    """Translate RVA128a0's adaptive per-eye peak baseline update."""
    if len(memory)!=0x360 or eye_index not in (0,1):
        raise ValueError('Supply original eye state and eye index 0 or 1')
    f=np.float32
    v=np.frombuffer(memory,dtype='<f4')
    i=eye_index
    v[0x280//4+i]=f(output[i+2])
    v[0x290//4+i]=f(v[0x290//4+i]+v[0x2c0//4+i])
    covariance=v[0x290//4+i]
    gain=f(covariance/f(covariance+v[0x2b0//4+i]))
    baseline=v[0x270//4+i]
    v[0x270//4+i]=f(baseline+f(gain*f(v[0x280//4+i]-baseline)))
    v[0x290//4+i]=f(f(f(1)-gain)*covariance)
    v[0x80//4+i]=v[0x270//4+i]

def update_peaks(memory, output, warmup_frames):
    """Translate RVA12a20, retaining its float64 +0.1 warmup arithmetic."""
    if len(memory)!=0x360:
        raise ValueError('Eye state must contain 0x360 bytes')
    v=np.frombuffer(memory,dtype='<f4')
    frames=struct.unpack_from('<i',memory,8)[0]
    for eye in (0,1):
        if frames > warmup_frames:
            candidate=np.float32(output[eye+2])
            if candidate > v[0x48//4+eye]:
                v[0x48//4+eye]=candidate
        else:
            v[0x48//4+eye]=np.float32(float(v[0x80//4+eye])+.1)

def update_invalid_origin_baseline(memory, output, interval, tolerance, eye_index):
    """Translate RVA12b70, called while that eye's origin is invalid.

    Preserve the source's additional right-eye covariance increment and its
    two noise profiles; do not make the eyes artificially symmetrical.
    """
    if len(memory)!=0x360 or eye_index not in (0,1):
        raise ValueError('Supply original eye state and eye index 0 or 1')
    f=np.float32
    i=eye_index
    counter_offset=0x10+4*i
    count=(struct.unpack_from('<I',memory,counter_offset)[0]+1)&0xffffffff
    struct.pack_into('<I',memory,counter_offset,count)
    signed_count=count if count<0x80000000 else count-0x100000000
    if signed_count<=interval:
        return
    v=np.frombuffer(memory,dtype='<f4')
    measurement=f(output[i+2])
    v[0x2e0//4+i]=measurement
    if i==1:
        v[0x2e8//4+i]=f(v[0x2e8//4+i]+v[0x300//4+i])
    delta=abs(f(measurement-v[0x38//4+i]))
    profile=i if f(tolerance)>delta else i+2
    covariance_index=0x2e8//4+i
    v[covariance_index]=f(v[covariance_index]+v[0x300//4+profile])
    covariance=v[covariance_index]
    gain=f(covariance/f(covariance+v[0x2f0//4+profile]))
    baseline=v[0x2d8//4+i]
    v[0x2d8//4+i]=f(baseline+f(gain*f(measurement-baseline)))
    v[covariance_index]=f(f(f(1)-gain)*covariance)
    v[0x38//4+i]=v[0x2d8//4+i]
    struct.pack_into('<I',memory,counter_offset,0)

def map_openness_wide(memory, filter_offset, openness, raw_value, eye_index):
    """Translate RVA12ea0's piecewise openness/wide mapping and wide filter."""
    if len(memory)!=0x360 or eye_index not in (0,1):
        raise ValueError('Supply original eye state and eye index 0 or 1')
    f=np.float32
    v=np.frombuffer(memory,dtype='<f4')
    current=f(openness)
    baseline=v[0x80//4+eye_index]
    minimum=v[0x38//4+eye_index]
    if current>baseline:
        wide=f(f(f(raw_value)-baseline)/f(v[0x48//4+eye_index]-baseline))
        wide=update_scalar(memory,filter_offset,wide)
        return f(1), f(1) if float(wide)>1.0 else wide
    if current>minimum:
        return f(f(current-minimum)/f(baseline-minimum)),f(0)
    return f(0),f(0)

def couple_wide_eyes(memory, output):
    """Translate RVA13030's bilateral wide-expression coupling in place."""
    if len(memory)!=0x360 or len(output)!=30:
        raise ValueError('Supply original eye state and 30 outputs')
    v=np.frombuffer(memory,dtype='<f4')
    if (np.float32(output[2])>v[0x80//4] and
            np.float32(output[3])>v[0x84//4]):
        if np.float32(output[4])>np.float32(output[5]):
            output[3]=np.float32(1)
            output[5]=np.float32(output[4])
        elif np.float32(output[5])>np.float32(output[4]):
            output[2]=np.float32(1)
            output[4]=np.float32(output[5])

def reset_expression_eye(memory, first_initial, second_initial, filter_initial,
                         covariance, process_noise, measurement_noise, left_eye):
    """Translate RVA111e0's per-eye expression-state/filter reset."""
    if len(memory)!=0x360 or type(left_eye) is not bool:
        raise ValueError('Supply original eye state and explicit left-eye selector')
    eye=0 if left_eye else 1
    struct.pack_into('<2f',memory,0x58+eye*8,first_initial,second_initial)
    for offset in (0x148+eye*0x20,0x208+eye*0x20):
        memory[offset+0x1c]=0
        initialize_scalar(memory,offset,filter_initial,covariance,process_noise,measurement_noise)
    struct.pack_into('<I',memory,0x70+eye*4,0)

def begin_eye_frame(memory, raw_presence, left_origin_valid, right_origin_valid,
                    *, presence_threshold=.5, reset_filter_initial=.5):
    """Translate main RVA f8ca..fb0d's presence, counters and warmup gate.

    Return fresh 30-slot internal outputs and whether subsequent expression
    processing should run. This is a partial stage, not a complete frame.
    """
    f=np.float32
    output=np.zeros(30,dtype='<f4')
    output[0],output[1]=presence(memory,raw_presence,.05,left_origin_valid,right_origin_valid)
    def integer(offset):
        return struct.unpack_from('<i',memory,offset)[0]
    def set_integer(offset,value):
        struct.pack_into('<I',memory,offset,value&0xffffffff)
    average=f(f(output[0]+output[1])/f(2))
    if f(presence_threshold)>=average:
        if memory[0]==1:
            set_integer(4,integer(4)+1)
        memory[0]=1
        set_integer(8,0)
        if integer(4)>5:
            output[2],output[3]=reset_after_absence(memory,reset_filter_initial,.8,.5,0)
        return output,False
    if memory[0]==0:
        set_integer(8,integer(8)+1)
    memory[0]=0
    set_integer(4,0)
    return output,integer(8)>20

def process_before_frown(memory, raw, left_origin_valid, right_origin_valid):
    """Translate main processing through RVA10169; frown stage still required.

    Returns partial internal outputs and whether to run the final numerical stage.
    """
    f=np.float32
    raw=np.asarray(raw,dtype='<f4')
    if raw.shape!=(5,) or not np.all(np.isfinite(raw)) or np.any(raw<0):
        raise ValueError('Supply five finite nonnegative eye-network outputs')
    output,ready=begin_eye_frame(memory,raw[0],left_origin_valid,right_origin_valid)
    if not ready:
        return output,False
    v=np.frombuffer(memory,dtype='<f4')
    def integer(offset):
        return struct.unpack_from('<i',memory,offset)[0]
    def set_integer(offset,value):
        struct.pack_into('<I',memory,offset,value&0xffffffff)
    output[2:4]=raw[1:3]
    set_integer(0xc,integer(0xc)+1)
    if integer(0xc)>15:
        for eye in (0,1):
            left_mid=f(f(v[0x38//4]+v[0x80//4])/f(2))
            right_mid=f(f(v[0x3c//4]+v[0x84//4])/f(2))
            if output[2]>left_mid and output[3]>right_mid:
                peak_mid=f(f(v[0x48//4+eye]+v[0x80//4+eye])/f(2))
                if integer(8)<=200 or peak_mid>output[2+eye]:
                    update_peak_baseline(memory,output,eye)
        set_integer(0xc,0)
    update_peaks(memory,output,200)
    for eye,valid in enumerate((left_origin_valid,right_origin_valid)):
        if valid:
            set_integer(0x10+4*eye,0)
        else:
            update_invalid_origin_baseline(memory,output,25,.05,eye)
    for eye in (0,1):
        output[2+eye],output[4+eye]=map_openness_wide(
            memory,0xc8+0x20*eye,output[2+eye],raw[1+eye],eye)
    couple_wide_eyes(memory,output)
    for eye,valid in enumerate((left_origin_valid,right_origin_valid)):
        offset=0x18+4*eye
        if float(output[2+eye])<.05 and valid:
            set_integer(offset,integer(offset)+1)
        elif float(output[2+eye])>=.05:
            set_integer(offset,0)
        if integer(offset)>10:
            output[2+eye]=f(.1)
    return output,True

def update_frown_baseline(memory, output, interval, tolerance, eye_index):
    """Translate RVA10ee0; adaptation stops once its counter exceeds interval.

    Unlike invalid-origin adaptation, this helper never resets the counter.
    """
    if len(memory)!=0x360 or eye_index not in (0,1):
        raise ValueError('Supply original eye state and eye index 0 or 1')
    f=np.float32
    i=eye_index
    counter_offset=0x20+4*i
    count=(struct.unpack_from('<I',memory,counter_offset)[0]+1)&0xffffffff
    struct.pack_into('<I',memory,counter_offset,count)
    signed=count if count<0x80000000 else count-0x100000000
    if signed>interval:
        return
    v=np.frombuffer(memory,dtype='<f4')
    measurement=f(output[6+i])
    v[0x330//4+i]=measurement
    covariance_index=0x338//4+i
    if i==1:
        v[covariance_index]=f(v[covariance_index]+v[0x350//4+i])
    profile=i if f(tolerance)>abs(f(measurement-v[0x28//4+i])) else i+2
    v[covariance_index]=f(v[covariance_index]+v[0x350//4+profile])
    covariance=v[covariance_index]
    gain=f(covariance/f(covariance+v[0x340//4+profile]))
    baseline=v[0x328//4+i]
    v[0x328//4+i]=f(baseline+f(gain*f(measurement-baseline)))
    v[covariance_index]=f(f(f(1)-gain)*covariance)
    v[0x28//4+i]=v[0x328//4+i]

def process_frown(memory, output, raw, left_origin_valid, right_origin_valid):
    """Translate RVA11390..1240b. Its result occupies SDK squeeze slots 6/7.

    The SDK reads frown from separate slots 8/9, which the traced numerical
    paths leave at the caller's initial zero.
    """
    f=np.float32
    v=np.frombuffer(memory,dtype='<f4')
    def increment(offset):
        n=(struct.unpack_from('<I',memory,offset)[0]+1)&0xffffffff
        struct.pack_into('<I',memory,offset,n)
        return n if n<0x80000000 else n-0x100000000
    for eye in (0,1):
        if float(output[2+eye])>.2:
            if increment(0x78+4*eye)>50:
                reset_expression_eye(memory,.1,.1,.1,10,.001,.05,eye==0)
        else:
            increment(0x70+4*eye)
            struct.pack_into('<I',memory,0x78+4*eye,0)
    for eye in (0,1):
        if f(raw[3+eye])>v[0x58//4+2*eye]:
            v[0x58//4+2*eye]=f(raw[3+eye])
    both_nonzero=f(f(raw[3])*f(10))!=0 and f(f(raw[4])*f(10))!=0
    no_origins=not left_origin_valid and not right_origin_valid
    if both_nonzero and float(output[2])<=.2 and float(output[3])<=.2 and no_origins:
        for eye in (0,1):
            if f(raw[3+eye])>v[0x68//4+eye]:
                v[0x68//4+eye]=f(raw[3+eye])
            v[0x68//4+eye]=update_scalar(memory,0x188+0x20*eye,v[0x68//4+eye])
    for eye in (0,1):
        v[0x58//4+2*eye]=update_scalar(memory,0x148+0x20*eye,v[0x58//4+2*eye])
    if v[0x5c//4]>=v[0x58//4]:
        v[0x5c//4]=f(abs(float(v[0x58//4])-.1))
    if v[0x64//4]>=v[0x60//4]:
        # Original right-eye path reads the LEFT maximum at VA11aa7.
        v[0x64//4]=f(abs(float(v[0x58//4])-.1))
    for eye,valid in enumerate((left_origin_valid,right_origin_valid)):
        output[6+eye]=f(raw[3+eye])
        if valid:
            struct.pack_into('<I',memory,0x20+4*eye,0)
        else:
            update_frown_baseline(memory,output,10,.05,eye)
            v[0x5c//4+2*eye]=v[0x28//4+eye]
    output[6:8]=0
    if struct.unpack_from('<i',memory,8)[0]<=200:
        return
    if both_nonzero and float(output[2])<.1 and float(output[3])<.1 and no_origins:
        for eye in (0,1):
            ratio=f(f(raw[3+eye])/v[0x68//4+eye])
            output[6+eye]=update_scalar(memory,0x108+0x20*eye,ratio)
    else:
        for eye in (0,1):
            maximum=0x58//4+2*eye
            minimum=maximum+1
            if float(abs(f(v[maximum]-v[minimum])))<=.3 and float(v[maximum])<=1:
                v[maximum]=f(float(v[minimum])+.3)
            if float(v[minimum])>=.6:
                v[minimum]=f(0)
            if f(raw[3+eye])>v[minimum] and v[maximum]>v[minimum]:
                ratio=f(f(f(raw[3+eye])-v[minimum])/f(v[maximum]-v[minimum]))
                output[6+eye]=update_scalar(memory,0x108+0x20*eye,ratio)
    for eye in (0,1):
        if output[6+eye]<=0 or float(output[2+eye])>.2:
            output[6+eye]=f(0)

class EyePostprocessor:
    """Portable expression numerical stage; never fabricates gaze metadata."""
    def __init__(self):
        self.memory=initialize_eye_state()

    def step(self, raw, *, left_origin_valid, right_origin_valid):
        output,ready=process_before_frown(self.memory,raw,left_origin_valid,right_origin_valid)
        if ready:
            process_frown(self.memory,output,np.asarray(raw,dtype='<f4'),
                          left_origin_valid,right_origin_valid)
        return output

class EyePostprocessorV1(EyePostprocessor):
    """Legacy six-slot stage; retains no v2 frown-processing history."""
    def step(self, raw, *, left_origin_valid, right_origin_valid):
        output, _ = process_before_frown(self.memory, raw, left_origin_valid, right_origin_valid)
        return output[:6]
