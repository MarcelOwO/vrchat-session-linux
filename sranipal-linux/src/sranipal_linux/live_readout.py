"""Read experimental published SDK frames without Windows binaries or device I/O.

This exposes the same bounded latest-frame transport as the native bridge.
The CLI omits images. SDK clients can request the auxiliary payload. Values and timing are experimental
until validated against real hardware and the original runtime.
"""
import argparse
import ctypes
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import stat
import struct
import sys
import time
from .frames import EyeData,EyeDataV2,Verbose,LipWire,LipWireV1,frame_directory,validate_frame,_check_host
from .frames import EYE_VERBOSE_END, EYE_LEGACY_VALUES_END, EYE_IMAGE_END, EYE_PREDICTION_END
from .readout import sdk_eye_values
from .lip_shapes import LipShapeV2

_HEADER=struct.Struct('<8sIIQ')
_TYPES={'eye':(2,EyeDataV2,EYE_IMAGE_END),'lip':(3,LipWire,320000),'lip-v1':(4,LipWireV1,320000)}
DEFAULT_MAX_AGE_NS=500_000_000

def publication_is_fresh(stamp, now, max_age_ns=DEFAULT_MAX_AGE_NS):
    return stamp is not None and 0 <= now-stamp <= max_age_ns


class PublicationRate:
    """Measure completed publications between two observed service snapshots."""
    def __init__(self):
        self.first = None
        self.latest = None

    def observe(self, count, stamp_ns):
        if count is None or count < 1 or stamp_ns is None:
            return
        if self.first is None:
            self.first = (count, stamp_ns)
        self.latest = (count, stamp_ns)

    def hz(self):
        if self.first is None:
            return None
        count = self.latest[0] - self.first[0]
        elapsed = self.latest[1] - self.first[1]
        return count * 1e9 / elapsed if count > 0 and elapsed > 0 else None


class LiveFrameError(RuntimeError):pass

@dataclass(frozen=True)
class LiveFrame:
    kind:str
    published_monotonic_ns:int
    age_ns:int
    data:object
    auxiliary_present:bool
    identity:tuple[int,int,int]

    auxiliary:bytes|None=None
    wearable_only:bool=False

    def as_dict(self):
        result={'schema':'sranipal-linux-live-v1','kind':self.kind,
                'published_monotonic_ns':self.published_monotonic_ns,'age_ms':self.age_ns/1_000_000,
                'auxiliary_present':self.auxiliary_present,'hardware_verified':False}
        value=self.data
        if self.kind in ('eye', 'eye-v1'):
            result.update(sdk_eye_values(value))
            if self.wearable_only:
                # Both SDK polling getters leave the caller's no_user byte
                # untouched when only camera measurements are available.
                result.update(eye_source='wearable-only', eye_image_available=False, no_user_raw=None)
                if self.kind == 'eye':
                    result.update(left_expression=None, right_expression=None)
        else:
            result.update(frame_sequence=value.frame,timestamp=value.time,
                timestamp_units='experimental-sdk-milliseconds',weights=list(value.weights))
            if self.kind=='lip':
                result['expressions']={shape.name:value.weights[shape] for shape in LipShapeV2}
        return result

def _read_exact(fd,size):
    result=bytearray()
    while len(result)<size:
        try:part=os.read(fd,size-len(result))
        except InterruptedError:continue
        if not part:raise LiveFrameError('Truncated published frame')
        result.extend(part)
    return bytes(result)

def read_live_frame(kind,*,directory=None,max_age_ns=DEFAULT_MAX_AGE_NS,clock_ns=time.monotonic_ns,include_auxiliary=False,skip_identity=None):
    """Return a fresh SDK-layout sample, or None if absent, stale or already seen.

    Frame identity changes with each atomic file replacement. The returned
    ctypes structure is an independent copy. Unrecognized or malformed files
    raise LiveFrameError rather than producing guessed values.
    """
    _check_host()
    file_kind = 'eye' if kind == 'eye-v1' else kind
    if file_kind not in _TYPES:raise ValueError('Unknown frame kind')
    if type(max_age_ns) is not int or max_age_ns<0:raise ValueError('Maximum age must be a nonnegative integer in nanoseconds')
    if not callable(clock_ns):raise TypeError('Clock must be callable')
    code,frame_type,extra=_TYPES[file_kind]
    root=Path(directory) if directory is not None else frame_directory()
    try:fd=os.open(root/(file_kind+'.frame'),os.O_RDONLY|os.O_CLOEXEC|os.O_NOFOLLOW|os.O_NONBLOCK)
    except FileNotFoundError:return None
    except OSError as error:raise LiveFrameError('Could not open published frame') from error
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid():raise LiveFrameError('Frame is not a same-user regular file')
        if info.st_size<_HEADER.size:raise LiveFrameError('Truncated frame header')
        magic,actual,length,stamp=_HEADER.unpack(_read_exact(fd,_HEADER.size))
        expected=ctypes.sizeof(frame_type)
        sizes = (expected, expected+extra)
        if file_kind == 'eye':
            sizes += (expected+EYE_VERBOSE_END, expected+EYE_PREDICTION_END)
        if magic!=b'SRLINUX1' or actual!=code or length not in sizes or info.st_size!=_HEADER.size+length:
            raise LiveFrameError('Invalid published frame header or size')
        now=clock_ns()
        if type(now) is not int or now<0:raise ValueError('Monotonic clock must return nonnegative integer nanoseconds')
        if not publication_is_fresh(stamp,now,max_age_ns):return None
        identity = (info.st_dev,info.st_ino,stamp)
        if identity == skip_identity:return None
        data=frame_type.from_buffer_copy(_read_exact(fd,expected))
        try:validate_frame(data)
        except (ValueError,TypeError) as error:raise LiveFrameError('Invalid published frame data') from error
        measurement_only = file_kind == 'eye' and length == expected + EYE_VERBOSE_END
        auxiliary = _read_exact(fd,length-expected) if (include_auxiliary or measurement_only) and length!=expected else None
        if measurement_only and auxiliary != bytes(data.verbose):
            raise LiveFrameError('Wearable-only payload differs from the frame measurements')
        if kind == 'eye-v1':
            data = EyeData.from_buffer_copy(data)
            if length != expected and not measurement_only:
                prefix = auxiliary if auxiliary is not None else _read_exact(fd, EYE_LEGACY_VALUES_END)
                data.verbose = Verbose.from_buffer_copy(prefix)
                values = struct.unpack_from('<6f', prefix, EYE_VERBOSE_END)
                try:
                    validate_frame(data)
                    if not all(map(math.isfinite, values)):
                        raise ValueError('Nonfinite legacy prediction value')
                except ValueError as error:
                    raise LiveFrameError('Invalid legacy eye payload') from error
                data.no_user = int(values[0] > 0)
                data.verbose.left.openness, data.verbose.right.openness = values[2:4]
        return LiveFrame(kind,stamp,now-stamp,data,length!=expected,identity,auxiliary if include_auxiliary else None,
                         wearable_only=measurement_only)
    finally:os.close(fd)

def positive(value):
    try:number=float(value)
    except ValueError as error:raise argparse.ArgumentTypeError('Expected a number') from error
    if not math.isfinite(number) or number<=0:raise argparse.ArgumentTypeError('Expected a positive finite number')
    return number

def main(argv=None):
    parser=argparse.ArgumentParser(description='Read experimental service output as JSON; no device is opened')
    parser.add_argument('--kind',choices=(*_TYPES, 'eye-v1'),required=True)
    parser.add_argument('--directory',help='Frame directory (defaults to the service runtime directory)')
    parser.add_argument('--follow',action='store_true',help='Print new frames and availability changes until interrupted')
    parser.add_argument('--interval',type=positive,default=.02,help='Polling interval in seconds in follow mode')
    args=parser.parse_args(argv);last=None;available=None
    try:
        while True:
            try:frame=read_live_frame(args.kind,directory=args.directory)
            except (LiveFrameError,OSError,ValueError,RuntimeError) as error:
                print(f'Live readout failed: {error}',file=sys.stderr);return 1
            if not args.follow:
                if frame is None:print('No fresh frame available',file=sys.stderr);return 2
                print(json.dumps(frame.as_dict(),allow_nan=False,separators=(',',':')));return 0
            if frame is None:
                if available is not False:
                    print(json.dumps({'schema':'sranipal-linux-live-v1','kind':args.kind,'available':False}),flush=True)
                available=False;last=None
            elif frame.identity!=last:
                output=frame.as_dict();output['available']=True
                print(json.dumps(output,allow_nan=False,separators=(',',':')),flush=True)
                available=True;last=frame.identity
            time.sleep(args.interval)
    except KeyboardInterrupt:return 0
    except BrokenPipeError:return 0

if __name__=='__main__':raise SystemExit(main())
