"""Standalone JSON-lines measurement readout from explicitly identified captures.

This command opens regular capture files only, never devices. It exposes the
current source-checked measurement boundaries without fabricating expressions,
host timestamps, convergence, or calibration quality.
"""
from dataclasses import asdict
import argparse
import json
import math
from pathlib import Path
import stat
import sys
from .frames import EyeData
from .eye_measurements import require_per_eye_fields,verbose_from_wearable,sample_from_htc_callback
from .tobii_protocol import ServiceFramer
from .tobii_link import PlatformUsbFramer,UsbServiceFramer,UsbServiceMessage
from .tobii_wearable import decode_wearable_payload
from .tobii_foveated import decode_foveated_payload

def _json_measurement(value):
    # SDK callback records carry IEEE floats independently of the validity bits.
    return value if math.isfinite(value) else None


def _vector(value):
    coordinates = (value.x, value.y, value.z) if hasattr(value, 'z') else (value.x, value.y)
    return [_json_measurement(component) for component in coordinates]


def eye_values(eye):
    return {'validity':int(eye.validity),'origin_mm':_vector(eye.origin_mm),
            'direction':_vector(eye.direction),'pupil_diameter_mm':_json_measurement(eye.pupil_diameter_mm),
            'openness':_json_measurement(eye.openness),'pupil_position':_vector(eye.pupil_position)}

# Consumer SDK TrackingImprovement enum, indexed by its signed integer value.
_IMPROVEMENT_NAMES = (
    'TRACKING_IMPROVEMENT_USER_POSITION_HMD',
    'TRACKING_IMPROVEMENT_CALIBRATION_CONTAINS_POOR_DATA',
    'TRACKING_IMPROVEMENT_CALIBRATION_DIFFERENT_BRIGHTNESS',
    'TRACKING_IMPROVEMENT_IMAGE_QUALITY',
    'TRACKING_IMPROVEMENT_INCREASE_EYE_RELIEF',
)

def tracking_feedback(improvements):
    if not 0 <= improvements.count <= len(improvements.items):
        raise ValueError('Invalid tracking improvement count')
    codes = list(improvements.items[:improvements.count])
    return {'tracking_improvements': codes,
            'tracking_improvement_names': [_IMPROVEMENT_NAMES[c] if 0 <= c < len(_IMPROVEMENT_NAMES)
                                           else None for c in codes]}

def sdk_eye_values(value):
    verbose=value.verbose
    def expression(x):return {'wide':x.wide,'squeeze':x.squeeze,'frown':x.frown}
    result = dict(frame_sequence=value.frame_sequence,timestamp=value.timestamp,
        timestamp_units='experimental-sdk-milliseconds',no_user_raw=int(value.no_user),
        left=eye_values(verbose.left),right=eye_values(verbose.right),
        combined=eye_values(verbose.combined.eye),
        convergence_valid=bool(verbose.combined.convergence_valid),
        convergence_mm=verbose.combined.convergence_mm,
        **tracking_feedback(verbose.improvements))
    if not isinstance(value, EyeData):
        result.update(left_expression=expression(value.left_expression), right_expression=expression(value.right_expression))
    return result

def wearable_readout(message,*,allow_partial=False):
    if message.message_type!=0x53 or message.opcode!=0x505 or message.status:
        raise ValueError('Expected successful unsolicited wearable event')
    fields=decode_wearable_payload(message.payload)
    if not allow_partial:
        require_per_eye_fields(fields)
    sample=verbose_from_wearable(fields, allow_partial=True)
    verbose=sample.verbose
    return {'schema':'sranipal-linux-readout-v1','source':'platform-wearable',
            'source_timestamp':sample.source_timestamp,'timestamp_units':'unresolved-device-clock',
            'left':eye_values(verbose.left),'right':eye_values(verbose.right),
            'combined':eye_values(verbose.combined.eye),
            'wearable_convergence':asdict(sample.convergence) if sample.convergence is not None else None,
            **tracking_feedback(verbose.improvements),
            'tracking_improvement_fields_complete':{26,27}.issubset(f.field_id for f in fields),
            'source_fields':{str(field.field_id):field.value for field in fields}}

def foveated_readout(message):
    """Expose original decoded fields without assigning unverified meanings."""
    if message.message_type!=0x53 or message.opcode!=0x509 or message.status:
        raise ValueError('Expected successful unsolicited foveated event')
    fields=decode_foveated_payload(message.payload)
    return {'schema':'sranipal-linux-readout-v1','source':'platform-wearable-foveated',
            'source_fields':[{'id':field.field_id,'value':field.value} for field in fields]}

def htc_readout(record):
    sample=sample_from_htc_callback(record);verbose=sample.verbose
    return {'schema':'sranipal-linux-readout-v1','source':'htc-64bit-callback',
            'source_frame':sample.source_frame,'source_timestamp_div1000':sample.source_timestamp_div1000,
            'wearable_source_timestamp':sample.clock_metadata.source_timestamp,
            'wearable_adjusted_timestamp':sample.clock_metadata.adjusted_timestamp,
            'timestamp_units':'htc-callback-low-uint32-div1000',
            'left':eye_values(verbose.left),'right':eye_values(verbose.right),
            'combined':eye_values(verbose.combined.eye),
            'convergence_valid':bool(verbose.combined.convergence_valid),
            'convergence_mm':verbose.combined.convergence_mm,
            **tracking_feedback(verbose.improvements)}

class RecordedEyeInput:
    """Decode an already-streaming capture without a transport or device commands."""
    def __init__(self, offset, allow_partial):
        from .limited_image_conversion import LimitedImageAssembler
        if type(offset) is not int or not -(1 << 63) <= offset < (1 << 63):
            raise ValueError('Clock offset must be a signed 64-bit integer')
        self.offset = offset
        self.allow_partial = allow_partial
        from .tracking_numerics import tracking_numeric_backend
        self.tracking_numeric_backend = tracking_numeric_backend()
        self.images = LimitedImageAssembler()

    def decode_limited_pair(self, packet):
        from .limited_image_event import decode_limited_image_fields
        from .limited_image_conversion import limited_image_from_fields
        fields = decode_limited_image_fields(packet.message.payload)
        return self.images.push(limited_image_from_fields(fields))

    def decode_timed_htc_sample(self, packet):
        from .eye_measurements import htc_sample_from_wearable
        fields = decode_wearable_payload(packet.message.payload)
        return htc_sample_from_wearable(fields, clock_offset=self.offset, allow_partial=self.allow_partial,
                                       backend=self.tracking_numeric_backend)

    def close(self):
        self.images.reset()


def _capture_events(stream, format, channel, length_mode):
    if format == 'timed-eye':
        from .timed_eye_capture import read_event_records
        if length_mode is not None:
            raise ValueError('Timed eye captures do not have USB envelopes')
        for message, offset in read_event_records(stream):
            yield UsbServiceMessage(0, message), offset
        return
    if format=='service':
        if length_mode is not None:raise ValueError('Inner service capture does not use USB length mode')
        framer=ServiceFramer()
    elif format=='usb':framer=UsbServiceFramer(length_mode=length_mode)
    elif format=='platform-usb':
        if length_mode is not None:raise ValueError('Platform USB uses its own envelope lengths')
        framer=PlatformUsbFramer(channel=channel)
    else:raise ValueError('Unknown capture format')
    while chunk := stream.read(65536):
        for packet in framer.feed(chunk):
            yield (UsbServiceMessage(0, packet) if format == 'service' else packet), None
    framer.finish()


def iter_readout(stream,*,format,length_mode=None,channel=None,allow_partial=False,sdk_clock_offset_us=None,association=None):
    if (format == 'platform-usb') != (channel is not None):
        raise ValueError('Select a channel only for platform-usb captures')
    if association is not None and format != 'timed-eye' and sdk_clock_offset_us is None:
        raise ValueError('Image association requires SDK replay')
    if format == 'htc-callback' and allow_partial:
        raise ValueError('Partial field selection requires wearable packets')
    if format=='htc-callback':
        if sdk_clock_offset_us is not None:raise ValueError('SDK image replay requires a service or USB capture')
        if length_mode is not None:raise ValueError('HTC callback records do not have USB envelopes')
        while True:
            record=stream.read(252)
            if not record:return
            if len(record)!=252:raise ValueError('Truncated HTC callback record')
            yield htc_readout(record)
    else:
        from contextlib import ExitStack
        with ExitStack() as resources:
            runtime = None
            if format == 'timed-eye' or sdk_clock_offset_us is not None:
                if format == 'timed-eye' and sdk_clock_offset_us is not None:
                    raise ValueError('Timed eye replay already contains clock offsets')
                from .eye_runtime import DEFAULT_ASSOCIATION, EyeRuntime
                if format == 'timed-eye':
                    from .timed_eye_capture import read_capture_options
                    recorded, recorded_partial = read_capture_options(stream)
                    allow_partial = allow_partial or recorded_partial
                    if association and recorded and association != recorded:
                        raise ValueError('Association conflicts with timed eye capture')
                    association = recorded or association
                decoder = RecordedEyeInput(0 if format == 'timed-eye' else sdk_clock_offset_us, allow_partial)
                runtime = resources.enter_context(EyeRuntime(decoder, association=association or DEFAULT_ASSOCIATION, publisher=lambda frame: None))
            for packet, offset in _capture_events(stream, format, channel, length_mode):
                message = packet.message
                if message.message_type != 0x53:
                    continue
                if runtime is not None:
                    if message.opcode not in (0x505, 0x508, 0x50b):
                        continue
                    if message.status:
                        raise ValueError('Expected a successful unsolicited eye event')
                    if format == 'timed-eye':
                        decoder.offset = offset
                    frame = runtime.consume(packet)
                    if frame is not None:
                        row = {'schema':'sranipal-linux-sdk-replay-v1',
                               'clock_offset_us':runtime.last_publication['clock_offset_us'],
                               'images':runtime.last_publication['images'], **sdk_eye_values(frame)}
                        if runtime.association == 'wearable-only':
                            row.update(eye_source='wearable-only',eye_image_available=False,
                                       left_expression=None,right_expression=None)
                        yield row
                elif message.opcode==0x505:
                    yield wearable_readout(message,allow_partial=allow_partial)
                elif message.opcode==0x509:
                    yield foveated_readout(message)


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('capture',type=Path)
    parser.add_argument('--format',required=True,choices=('service','usb','platform-usb','htc-callback','timed-eye'))
    parser.add_argument('--length-mode',choices=('total','excludes-prefix'))
    parser.add_argument('--channel',type=int,choices=range(12),help='Platform USB input channel')
    parser.add_argument('--allow-partial-measurements',action='store_true',help='Expose available wearable fields and clear missing validity bits')
    parser.add_argument('--sdk-clock-offset-us',type=int,help='Replay streaming image and wearable events through the SDK pipeline with this fixed signed clock offset in microseconds')
    from .timed_eye_capture import ASSOCIATIONS
    parser.add_argument('--association',choices=ASSOCIATIONS,help='Image association for SDK replay of older or raw recordings')
    args=parser.parse_args(argv)
    if args.sdk_clock_offset_us is not None and args.format=='timed-eye':
        parser.error('Timed eye replay already contains clock offsets')
    if args.sdk_clock_offset_us is not None and args.format=='htc-callback':
        parser.error('SDK image replay requires a service or USB capture')
    if (args.format=='platform-usb')!=(args.channel is not None):
        parser.error('--channel is required only for platform-usb captures')
    if args.allow_partial_measurements and args.format=='htc-callback':
        parser.error('Partial measurements require wearable packets')
    if (args.format=='usb')!=(args.length_mode is not None):
        parser.error('--length-mode is required only for USB captures')
    # Refuse device paths, including device files reached through symlinks.
    if not stat.S_ISREG(args.capture.stat().st_mode):parser.error('Capture must be a regular file')
    with args.capture.open('rb') as stream:
        for sample in iter_readout(stream,format=args.format,length_mode=args.length_mode,channel=args.channel,
                                   allow_partial=args.allow_partial_measurements,sdk_clock_offset_us=args.sdk_clock_offset_us,association=args.association):
            print(json.dumps(sample,allow_nan=False,separators=(',',':')))
    return 0

if __name__=='__main__':sys.exit(main())
