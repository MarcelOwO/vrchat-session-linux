"""Native clock sample ownership; Python presents stable sample objects only."""
import ctypes as C
from functools import lru_cache
import struct
import threading
import weakref
from .rust_library import default_library,load_library
from .time_sync import TimeSyncEstimator,SyncSample

OUTPUT=416

@lru_cache(maxsize=4)
def _library(path):
    lib=load_library(path)
    signatures={
        'srl_timesync_create':[C.POINTER(C.c_uint64)],
        'srl_timesync_close':[C.c_uint64],
        'srl_timesync_step':[C.c_uint64,C.c_uint32,C.c_void_p,C.c_size_t,C.c_void_p,C.c_size_t,C.POINTER(C.c_size_t)],
        'srl_tracker_clock_codec':[C.c_uint32,C.c_void_p,C.c_size_t,C.c_void_p,C.c_size_t,C.POINTER(C.c_size_t)],
    }
    for name,args in signatures.items():
        fn=getattr(lib,name);fn.argtypes=args;fn.restype=C.c_int32
    return lib

def library():return _library(str(default_library()))
def _status(code):
    if code==0:return
    if code in (1,10,11,13):raise ValueError(f'Invalid Rust time-sync input or capacity: {code}')
    if code==4:raise MemoryError('Rust time-sync allocation or handle exhaustion')
    if code==5:raise RuntimeError('Rust time-sync estimator is closed')
    raise RuntimeError(f'Rust time-sync failure: {code}')

@lru_cache(maxsize=4)
def _gate_function(lib):
    # WIRE-only deployments may have the earlier estimator ABI.
    fn = lib.srl_timesync_wearable_gate
    fn.argtypes = [C.c_uint64, C.c_uint64, C.c_uint32, C.c_double]
    fn.restype = C.c_int32
    return fn


def prepare_wearable_clock_gate():
    """Resolve the estimator gate for service preflight before opening its transport."""
    return _gate_function(library())


def codec(kind,data=b''):
    output=C.create_string_buffer(22);written=C.c_size_t()
    _status(library().srl_tracker_clock_codec(kind,C.c_char_p(data),len(data),output,22,C.byref(written)))
    return C.string_at(output,written.value)

class RustTimeSyncEstimator(TimeSyncEstimator):
    def __init__(self,*,backend=None):
        self.backend='rust';self._lib=library();self._lock=threading.RLock()
        self._output=C.create_string_buffer(OUTPUT);self._cache={}
        handle=C.c_uint64();_status(self._lib.srl_timesync_create(C.byref(handle)));self._handle=handle.value
        self._finalizer=weakref.finalize(self,self._lib.srl_timesync_close,self._handle)
    @property
    def closed(self):return not self._finalizer.alive
    def close(self):
        with self._lock:self._finalizer();self._cache.clear()
    def _action(self,action,data=b''):
        if self.closed:raise RuntimeError('Rust time-sync estimator is closed')
        written=C.c_size_t()
        _status(self._lib.srl_timesync_step(self._handle,action,C.c_char_p(data),len(data),self._output,OUTPUT,C.byref(written)))
        raw=C.string_at(self._output,written.value)
        revision,offset,flags,count,accepted,reserved=struct.unpack_from('<Qq4I',raw)
        if count>10 or flags>7 or accepted>1 or reserved or len(raw)!=96+count*32:
            raise RuntimeError('Invalid native time-sync snapshot')
        cache={}
        def sample(at,present=True):
            if not present:return None
            identity,before,after,device=struct.unpack_from('<4Q',raw,at)
            value=self._cache.get(identity) or cache.get(identity)
            if value is None:value=SyncSample(before,after,device)
            cache[identity]=value
            return value
        last=sample(32,flags&2);selected=sample(64,flags&4)
        samples=[sample(96+i*32) for i in range(count)]
        self._cache=cache
        return offset if flags&1 else None,last,selected,samples,bool(accepted)
    def _snapshot(self):
        with self._lock:return self._action(3)
    def wearable_clock_gate(self, now_us, max_age):
        """Read the selected offset and sample age together without a history snapshot."""
        if type(now_us) is not int or not 0 <= now_us < (1 << 64):
            raise ValueError('Expected unsigned monotonic microseconds')
        if max_age is not None and (isinstance(max_age, bool) or not isinstance(max_age, (int, float))):
            raise ValueError('Expected a numeric clock age limit')
        with self._lock:
            code = _gate_function(self._lib)(self._handle, now_us, max_age is not None,
                                             0.0 if max_age is None else max_age)
        if code < 0:
            _status(-code)
        if code > 2:
            raise RuntimeError(f'Unknown native estimate gate result: {code}')
        return ('allow', 'unsynchronized', 'stale')[code]

    @property
    def offset(self):return self._snapshot()[0]
    @offset.setter
    def offset(self,value):
        if value is not None and (type(value) is not int or not -(1<<63)<=value<(1<<63)):
            raise ValueError('Expected an optional signed 64-bit replay offset')
        with self._lock:self._action(4,struct.pack('<Bq',int(value is not None),value or 0))
    @property
    def last_sample(self):return self._snapshot()[1]
    @property
    def selected_sample(self):return self._snapshot()[2]
    @property
    def samples(self):return self._snapshot()[3]
    def update(self,before,after,device):
        if any(type(x) is not int or not 0<=x<2**62 for x in (before,after,device)):
            raise ValueError('Expected bounded nonnegative microsecond timestamps')
        with self._lock:return self._action(1,struct.pack('<3Q',before,after,device))[4]
    def reset(self):
        with self._lock:self._action(2)
