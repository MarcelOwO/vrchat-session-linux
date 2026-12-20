"""Source-derived limited-image packing for the HTC eye expression input.

The original 64-bit callback copies 10,000 bytes from each of two image
pointers; its process path horizontally concatenates those buffers. The device
stream's conversion to these callback buffers and timing are not established.
"""
from dataclasses import dataclass
import numpy as np

@dataclass(frozen=True)
class LimitedImagePair:
    first: bytes
    second: bytes
    def __post_init__(self):
        if not isinstance(self.first,bytes) or not isinstance(self.second,bytes):
            raise TypeError('Callback image buffers must be immutable bytes')
        if len(self.first)!=10000 or len(self.second)!=10000:
            raise ValueError('Each limited image must contain exactly 10000 bytes')
    def packed(self):
        first=np.frombuffer(self.first,dtype=np.uint8).reshape(100,100)
        second=np.frombuffer(self.second,dtype=np.uint8).reshape(100,100)
        return np.concatenate((first,second),axis=1)
