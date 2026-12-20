"""Source-derived limited-image region sampling, without device I/O.

Service 1.16.36.0 VA632d10 requires an 8-bit 200x200 region, then samples
pixels at even rows and columns into a 100x100 buffer. Region slot meanings
are derived from its 32-bit image-collection intermediate layout; joining
wire fields to that intermediate record remains a separate boundary.
"""
from dataclasses import dataclass
import math
import time
from .tobii_wearable import DecodeError

@dataclass(frozen=True)
class LimitedRegion:
    eye_id: int
    width: int
    height: int
    stride: int
    offset: int

def sample_limited_region(data,region,*,bits_per_pixel,backend=None):
    """Return the 10,000 source-sampled bytes; reject unsafe source ranges."""
    if not isinstance(data,bytes):raise TypeError('Expected immutable image bytes')
    if not isinstance(region,LimitedRegion):raise TypeError('Expected LimitedRegion')
    if type(bits_per_pixel) is not int or bits_per_pixel!=8:
        raise DecodeError('Source limited-image path requires 8 bits per pixel')
    if any(type(v) is not int for v in (region.eye_id,region.width,region.height,region.stride,region.offset)):
        raise DecodeError('Region attributes must be integers')
    if region.eye_id not in (0,1) or (region.width,region.height)!=(200,200):
        raise DecodeError('Expected a supported 200x200 eye region')
    if (region.stride<200 or region.offset<0 or len(data)<region.stride*region.height or
        region.offset+198*region.stride+199>len(data)):
        raise DecodeError('Image region exceeds source buffer')
    from .wire_backend import wire_backend
    if wire_backend(backend)=='rust':
        from .rust_payload import sample
        return sample(data,region,bits_per_pixel)
    return b''.join(data[region.offset+row*region.stride:region.offset+row*region.stride+200:2]
                    for row in range(0,200,2))

@dataclass(frozen=True)
class LimitedImage:
    eye_id: int
    source_frame: int
    source_timestamp: int
    pixels: bytes

def limited_image_from_fields(fields,*,backend=None):
    """Project the first source image region, retaining source frame/time.

    Source callback uses the first region only and accepts eye IDs 0 and 1.
    Both clock units and semantic left/right mapping remain unverified.
    """
    from .image_collection import image_collection_from_fields
    fields=tuple(fields);ids={field.field_id for field in fields}
    if not {1,2,4,8,15}.issubset(ids):raise DecodeError('Incomplete limited-image profile')
    from .wire_backend import wire_backend
    backend=wire_backend(backend)
    if backend=='rust':
        from .rust_payload import limited_image
        return limited_image(fields)
    collection=image_collection_from_fields(fields,backend=backend)
    import struct
    record=collection.record
    if struct.unpack_from('<I',record,0x20)[0]<1:raise DecodeError('Limited image has no region')
    eye=struct.unpack_from('<I',record,0x24)[0]
    width,height,stride,offset=struct.unpack_from('<4I',record,0x38)
    bits=struct.unpack_from('<I',record,8)[0]
    sequence=struct.unpack_from('<I',record,0x10)[0]
    timestamp=struct.unpack_from('<Q',record,0)[0]
    region=LimitedRegion(eye,width,height,stride,offset)
    return LimitedImage(eye,sequence,timestamp,sample_limited_region(collection.blob,region,bits_per_pixel=bits,backend=backend))

@dataclass(frozen=True)
class LimitedPair:
    first: LimitedImage
    second: LimitedImage
    arrival_times: tuple[float,float] | None = None
    @property
    def same_frame(self):return self.first.source_frame==self.second.source_frame
    def packed(self):
        from .eye_images import LimitedImagePair
        return LimitedImagePair(self.first.pixels,self.second.pixels).packed()

def _sequence_gate(previous,first_pending,second_pending,sequence):
    if sequence==previous:return True,previous
    if ((sequence-previous)&0xffffffff)>=2:return True,sequence
    return first_pending or second_pending,previous

def _validate_image(image):
    if not isinstance(image,LimitedImage):raise TypeError('Expected a limited image')
    if type(image.eye_id) is not int or image.eye_id not in (0,1) or type(image.source_frame) is not int or not 0<=image.source_frame<=0xffffffff:
        raise ValueError('Invalid limited-image identity')
    if type(image.source_timestamp) is not int or not 0<=image.source_timestamp<1<<64:
        raise ValueError('Invalid limited-image timestamp')
    if not isinstance(image.pixels,bytes) or len(image.pixels)!=10000:raise ValueError('Invalid limited-image data')

class LimitedImageAssembler:
    """Serialized service pairing policy; expose mismatched IDs to callers.

    Source VA63316c..633284 may pair samples with different frame IDs. This
    class reproduces its sequence gate but reports both IDs rather than claiming
    simultaneous capture. Invalid samples are rejected before state mutation.
    """
    def __new__(cls,*,backend=None):
        if cls is LimitedImageAssembler:
            from .wire_backend import wire_backend
            if wire_backend(backend)=='rust':
                from .rust_images import RustLimitedImageAssembler
                return object.__new__(RustLimitedImageAssembler)
        return object.__new__(cls)

    def __init__(self,*,backend=None):
        self.backend='python'
        self.previous_frame=0;self.pending=[None,None];self.pending_arrivals=[None,None]
        self.max_pending_age=None;self.arrival_clock=time.monotonic;self.expired_pending_images=0

    def configure_freshness(self,maximum,*,clock=time.monotonic):
        """Opt into host-arrival expiry; the Windows source timeout is unknown."""
        if isinstance(maximum,bool) or not isinstance(maximum,(int,float)) or not math.isfinite(maximum) or maximum<=0:
            raise ValueError('Maximum image age must be finite and positive')
        if not callable(clock):raise TypeError('Arrival clock must be callable')
        if any(item is not None for item in self.pending):raise RuntimeError('Cannot change freshness with images pending')
        self.max_pending_age=float(maximum);self.arrival_clock=clock
    def push(self,image):
        _validate_image(image)
        now=None
        if self.max_pending_age is not None:
            now=self.arrival_clock()
            if isinstance(now,bool) or not isinstance(now,(int,float)) or not math.isfinite(now):
                raise ValueError('Arrival clock returned an invalid time')
            for index,arrival in enumerate(self.pending_arrivals):
                if arrival is not None and (now<arrival or now-arrival>self.max_pending_age):
                    self.pending[index]=None;self.pending_arrivals[index]=None
                    self.expired_pending_images+=1
        sequence=image.source_frame
        admitted,self.previous_frame=_sequence_gate(self.previous_frame,self.pending[0] is not None,
                                                    self.pending[1] is not None,sequence)
        if not admitted:return None
        self.pending[image.eye_id]=image
        self.pending_arrivals[image.eye_id]=now
        if all(x is not None for x in self.pending):
            times=tuple(self.pending_arrivals) if self.max_pending_age is not None else None
            pair=LimitedPair(*self.pending,arrival_times=times)
            self.pending=[None,None];self.pending_arrivals=[None,None];return pair
        return None
    def reset(self):self.previous_frame=0;self.pending=[None,None];self.pending_arrivals=[None,None]
