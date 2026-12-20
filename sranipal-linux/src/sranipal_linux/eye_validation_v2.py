"""Record exact ViveSR eye camera/predictor pairs using the public x64 client ABI."""
import ctypes as C
from collections import OrderedDict
from contextlib import nullcontext
import hashlib
import math
import multiprocessing
import os
from pathlib import Path
import struct
import sys
import time

from .frames import Verbose, _check_host

META = struct.Struct('<iiBB30f')
IMAGE_SIZE = 20000
_FIELD_SIZES = {11: (IMAGE_SIZE, 4, 4, 200), 14: (120, IMAGE_SIZE, 4, 4)}
_WINDOW = 32
_STARTUP_TEARDOWN_SECONDS = 10
_ZERO_IMAGE = bytes(IMAGE_SIZE)


class _Descriptor(C.Structure):
    _fields_ = [('reserved', C.c_int16), ('field', C.c_int16), ('padding', C.c_int32),
                ('length', C.c_size_t), ('buffer', C.c_void_p)]


def _function(library, name, *args):
    func = getattr(library, name)
    func.argtypes = list(args)
    func.restype = C.c_int32
    return func


def _check(status, operation):
    if status:
        raise RuntimeError(f'{operation} returned {status}')


class _Module:
    def __init__(self, client, kind):
        self.kind = kind
        # Initial(2) creates, initializes, links and starts both modules. The
        # runtime's subsequent CreateModule(type) returns the same shared ID.
        create = _function(client, 'ViveSR_CreateModule', C.c_int32, C.POINTER(C.c_int32))
        handle = C.c_int32(-1)
        _check(create(kind, C.byref(handle)), f'CreateModule({kind})')
        if not 0 <= handle.value <= 32767:
            raise ValueError(f'Invalid module {kind} handle {handle.value}')
        self.handle = handle.value
        get_sizes = _function(client, 'ViveSR_GetMultiDataSize', C.c_int32, C.POINTER(_Descriptor), C.c_int32)
        self.get = _function(client, 'ViveSR_GetMultiData', C.c_int32, C.POINTER(_Descriptor), C.c_int32)
        query = (_Descriptor * 4)()
        for index, field in enumerate(query):
            field.field = index
        _check(get_sizes(self.handle, query, 4), f'GetMultiDataSize({kind})')
        sizes = tuple(field.length for field in query)
        if sizes != _FIELD_SIZES[kind]:
            raise ValueError(f'Unsupported module {kind} field sizes {sizes}')
        # ViveSR_API reloads the current table for each descriptor. A single
        # command alone does not guarantee that a publication stayed current.
        order = (1, 2, 0, 3, 1, 2) if kind == 11 else (2, 3, 0, 1, 2, 3)
        self.fields = (_Descriptor * len(order))()
        self.buffers = tuple((C.c_ubyte * sizes[field])() for field in order)
        self.torn_reads = 0
        for field, index, buffer in zip(self.fields, order, self.buffers):
            field.field, field.length, field.buffer = index, sizes[index], C.addressof(buffer)

    def read(self):
        status = self.get(self.handle, self.fields, len(self.fields))
        if status == 13:
            return None
        _check(status, f'GetMultiData({self.kind})')
        seq, stamp, first, second, end_seq, end_stamp = self.buffers
        if bytes(seq) != bytes(end_seq) or bytes(stamp) != bytes(end_stamp):
            self.torn_reads += 1
            return None
        if self.kind == 11:
            image, verbose = first, second
            measurement = Verbose.from_buffer_copy(verbose)
            flags = (measurement.left.validity & 1, measurement.right.validity & 1)
            data = flags
        else:
            values, image = first, second
            data = struct.unpack('<30f', values)
            if not all(map(math.isfinite, data)):
                raise ValueError('Nonfinite v2 predictor output')
        key = (struct.unpack('<i', seq)[0], struct.unpack('<i', stamp)[0])
        return key, bytes(image), data


def collect(read_camera, read_prediction, count, seconds, *, clock=time.monotonic, sleep=time.sleep):
    if not 1 <= count <= 300 or not 0 < seconds <= 60:
        raise ValueError('Expected 1–300 frames and a positive timeout of at most 60 seconds')
    pending = [OrderedDict(), OrderedDict()]
    recent = [OrderedDict(), OrderedDict()]
    matched = {}
    observed = [0, 0]
    mismatches = empty_pairs = 0
    deadline = clock() + seconds
    while len(matched) < count and clock() < deadline:
        for side, read in enumerate((read_camera, read_prediction)):
            sample = read()
            if sample is None:
                continue
            key, image, data = sample
            if key in matched:
                _, packed, flags, values = matched[key]
                previous = packed, (flags if side == 0 else values)
            elif key in pending[side]:
                packed, payload, _ = pending[side][key]
                previous = packed, payload
            else:
                previous = recent[side].get(key)
            if previous is not None:
                if previous != (image, data):
                    raise ValueError(f'A module returned conflicting data for sequence/timestamp {key}')
                continue
            recent[side][key] = (image, data)
            if len(recent[side]) > _WINDOW:
                recent[side].popitem(last=False)
            observed[side] += 1
            pending[side][key] = (image, data, observed[side])
            if len(pending[side]) > _WINDOW:
                pending[side].popitem(last=False)
            if key in pending[1-side]:
                camera_image, flags, _ = pending[0].pop(key)
                pred_image, values, order = pending[1].pop(key)
                if camera_image != pred_image:
                    mismatches += 1
                elif key == (0, 0) and flags == (0, 0) and camera_image == _ZERO_IMAGE and not any(values):
                    # Empty runtime module buffers are indistinguishable from
                    # an all-zero measurement before the first real frame.
                    empty_pairs += 1
                else:
                    matched[key] = (order, pred_image, flags, values)
                    if len(matched) == count:
                        break
        if len(matched) < count:
            sleep(.001)
    # An older prediction can acquire its matching camera snapshot later.
    records = [META.pack(*key, *flags, *values) + image
               for key, (_, image, flags, values) in sorted(matched.items(), key=lambda item: item[1][0])]
    return records, dict(camera_observations=observed[0], prediction_observations=observed[1],
                         matching_metadata_with_different_pixels=mismatches, empty_startup_pairs=empty_pairs)


def _capture_here(library, count, seconds):
    _check_host()
    if C.sizeof(_Descriptor) != 24 or C.sizeof(Verbose) != 200:
        raise RuntimeError('Unexpected ViveSR x64 ABI sizes')
    library = Path(library).resolve(strict=True)
    client_path = library.with_name('ViveSR_Client.dll')
    digest = hashlib.sha256(client_path.read_bytes()).hexdigest()
    with os.add_dll_directory(str(library.parent)) if os.name == 'nt' else nullcontext():
        client = C.CDLL(str(client_path))
        sdk = C.CDLL(str(library))
        initial = _function(sdk, 'Initial', C.c_int32, C.c_void_p)
        release = _function(sdk, 'Release', C.c_int32)
        _check(initial(2, None), 'Eye v2 Initial')
        try:
            camera = _Module(client, 11)
            prediction = _Module(client, 14)
            records, report = collect(camera.read, prediction.read, count, seconds)
            return records, dict(report, client_library_sha256=digest,
                                 camera_bracket_changes=camera.torn_reads,
                                 prediction_bracket_changes=prediction.torn_reads)
        finally:
            status = release(2)
            if status and sys.exc_info()[0] is not None:
                print(f'Eye v2 Release also returned {status}', file=sys.stderr)
            else:
                _check(status, 'Eye v2 Release')


def _capture_worker(library, count, seconds, buffer, reply):
    with reply:
        try:
            records, report = _capture_here(library, count, seconds)
            output = memoryview(buffer).cast('B')
            width = META.size + IMAGE_SIZE
            for index, record in enumerate(records):
                output[index * width:(index + 1) * width] = record
            reply.send((len(records), report))
        except (OSError, AttributeError, ValueError, RuntimeError) as error:
            reply.send((None, str(error)[:2048]))


def capture(library, count, seconds):
    """Run native calls in a disposable process, including Initial and Release."""
    if not 1 <= count <= 300 or not 0 < seconds <= 60:
        raise ValueError('Expected 1–300 frames and a positive timeout of at most 60 seconds')
    context = multiprocessing.get_context('spawn')
    width = META.size + IMAGE_SIZE
    buffer = context.RawArray('B', count * width)
    reader, writer = context.Pipe(duplex=False)
    process = context.Process(target=_capture_worker, args=(library, count, seconds, buffer, writer))
    with reader, writer:
        process.start()
        try:
            writer.close()
            # Account for process startup, the two module size queries and
            # SDK teardown. A hung native call cannot obey a Python deadline.
            process.join(seconds + _STARTUP_TEARDOWN_SECONDS)
            if process.is_alive():
                raise TimeoutError('Eye v2 SDK did not return within the capture plus 10-second startup/teardown allowance')
            if process.exitcode != 0 or not reader.poll():
                raise RuntimeError(f'Eye v2 capture worker exited with status {process.exitcode}')
            try:
                length, report = reader.recv()
            except EOFError as error:
                raise RuntimeError('Eye v2 SDK worker exited without returning a capture') from error
            if length is None:
                raise RuntimeError(report)
            if type(length) is not int or not 0 <= length <= count:
                raise ValueError('Invalid v2 capture worker result')
            data = memoryview(buffer).cast('B')
            return [bytes(data[i * width:(i + 1) * width]) for i in range(length)], report
        finally:
            if process.is_alive():
                process.kill()
                process.join()
            process.close()
