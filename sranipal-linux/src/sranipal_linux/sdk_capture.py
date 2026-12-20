"""Bounded, checksummed archive of fixed-size public SDK records."""
import hashlib
import os
import struct

_HEADER = struct.Struct('<8sIII32s')


def save_records(path, magic, version, requested, sdk_digest, count, records):
    if not 1 <= requested <= 300 or not 0 <= count <= requested:
        raise ValueError('Invalid SDK capture dimensions')
    sdk_hash = bytes.fromhex(sdk_digest)
    if len(sdk_hash) != 32:
        raise ValueError('Expected a SHA-256 SDK digest')
    header = _HEADER.pack(magic, version, requested, count, sdk_hash)
    checksum = hashlib.sha256(header)
    with open(path, 'xb', opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
        try:
            stream.write(header)
            written = 0
            for record in records:
                stream.write(record)
                checksum.update(record)
                written += 1
            if written != count:
                raise ValueError('SDK capture record count mismatch')
            stream.write(checksum.digest())
            stream.flush()
        except BaseException:
            stream.close()
            path.unlink()
            raise


def load_records(path, magic, sizes, decode):
    with path.open('rb') as stream:
        header = stream.read(_HEADER.size)
        if len(header) != _HEADER.size:
            raise ValueError('Incomplete SDK capture header')
        actual, version, requested, count, sdk_hash = _HEADER.unpack(header)
        if actual != magic or version not in sizes or not 1 <= requested <= 300 or count > requested:
            raise ValueError('Invalid SDK capture header')
        checksum = hashlib.sha256(header)
        samples = []
        for _ in range(count):
            record = stream.read(sizes[version])
            if len(record) != sizes[version]:
                raise ValueError('Truncated SDK capture frame')
            checksum.update(record)
            samples.append(decode(version, record))
        if stream.read(33) != checksum.digest():
            raise ValueError('SDK capture checksum or length mismatch')
    return samples, version, requested, sdk_hash.hex()
