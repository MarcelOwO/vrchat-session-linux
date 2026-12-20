#!/usr/bin/env python3
"""Execute the original SDK and client callback registration entrypoints in memory."""
import argparse
import hashlib
import json
from pathlib import Path
import struct

import pefile
from unicorn import Uc, UC_ARCH_X86, UC_HOOK_CODE, UC_MODE_64
from unicorn.x86_const import (UC_X86_REG_R8, UC_X86_REG_RAX, UC_X86_REG_RCX,
                               UC_X86_REG_RDX, UC_X86_REG_RIP, UC_X86_REG_RSP)

# SDKs share their code section; the corresponding client builds differ.
BUILDS = {
    '1.3.0.8': ('58aaa3ba3e3c3501af79cf80d2c0deed584a7927742beac3a78511b8c328e83e',
                '68bd2d936f6ea29d6202ff7149bdb9dc73512295dd00fb9df8b10df8d750a69a',
                (0xd50c, 0xd504, 0xd4e0)),
    '1.3.2.0': ('ad7cc9e96c00c7d5a04f1391358a1307d16dd4d4f6509e2b5364d3c5e63f7df7',
                '8453ea49487f4cb24f4cb341f51bae76cda0d97170390613aec24b33e2e233cd',
                (0xd534, 0xd578, 0xd510)),
}
BASE, HEAP, STACK, END = 0x180000000, 0x30000000, 0x31008008, 0x3100f000


class Machine:
    def __init__(self, path, digest):
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError(f'Unexpected original DLL: {path}')
        pe = pefile.PE(data=raw)
        self.exports = {s.name.decode(): s.address for s in pe.DIRECTORY_ENTRY_EXPORT.symbols if s.name}
        self.uc = Uc(UC_ARCH_X86, UC_MODE_64)
        self.uc.mem_map(BASE, (pe.OPTIONAL_HEADER.SizeOfImage + 4095) & ~4095)
        self.uc.mem_write(BASE, pe.get_memory_mapped_image())
        self.uc.mem_map(HEAP, 0x10000)
        self.uc.mem_map(STACK & ~0xffff, 0x10000)
        self.cursor = HEAP

    def alloc(self, n):
        start = self.cursor
        self.cursor += (n + 15) & ~15
        assert self.cursor <= HEAP + 0x10000, 'fixture heap exhausted'
        return start

    def write(self, addr, fmt, *args):
        self.uc.mem_write(addr, struct.pack('<' + fmt, *args))

    def read(self, addr, fmt):
        return struct.unpack('<' + fmt, self.uc.mem_read(addr, struct.calcsize('<' + fmt)))

    def hook(self, address, callback):
        def invoke(uc, _, size, data):
            rcx, rdx, r8 = (uc.reg_read(reg) for reg in (UC_X86_REG_RCX, UC_X86_REG_RDX, UC_X86_REG_R8))
            value = callback(rcx, rdx, r8)
            sp = uc.reg_read(UC_X86_REG_RSP)
            target, = self.read(sp, 'Q')
            if value is not None:
                uc.reg_write(UC_X86_REG_RAX, value & 0xffffffffffffffff)
            uc.reg_write(UC_X86_REG_RSP, sp + 8)
            uc.reg_write(UC_X86_REG_RIP, target)
        self.uc.hook_add(UC_HOOK_CODE, invoke, begin=address, end=address)

    def imported(self, slot, function):
        address = self.alloc(16)
        self.write(BASE + slot, 'Q', address)
        self.hook(address, function)

    def move(self, dest, src, length):
        if length:
            self.uc.mem_write(dest, bytes(self.uc.mem_read(src, length)))
        return dest

    def call(self, export, *args):
        self.write(STACK, 'Q', END)
        self.uc.reg_write(UC_X86_REG_RSP, STACK)
        for reg, arg in zip((UC_X86_REG_RCX, UC_X86_REG_RDX, UC_X86_REG_R8), args):
            self.uc.reg_write(reg, arg)
        self.uc.emu_start(BASE + self.exports[export], END, count=10000)
        assert self.uc.reg_read(UC_X86_REG_RIP) == END, f'{export} did not return'
        return struct.unpack('<i', struct.pack('<I', self.uc.reg_read(UC_X86_REG_RAX) & 0xffffffff))[0]


def success(*_):
    return 0


class Client(Machine):
    def __init__(self, directory, version):
        _, sha, (new, delete, cookie) = BUILDS[version]
        super().__init__(directory / 'ViveSR_Client.dll', sha)
        self.queries = []
        self.ports = []
        self.info_status = {}
        self.info_port = 37901
        self.info_state = 2
        self.hook(BASE + new, lambda n, *_: self.alloc(n))
        self.hook(BASE + cookie, lambda *_: None)  # preserves the computed return value
        for stub in (delete, 0x1750, 0x2370, 0x2320):
            self.hook(BASE + stub, success)
        self.imported(0x102a8, self.move)
        self.imported(0x102f0, success)  # free, when the handler vector grows
        self.imported(0x10380, success)  # duplicate-registration log stream
        self.hook(BASE + 0x2e90, self.exchange)
        self.hook(BASE + 0x19f0, self.subscriber)
        # An empty, constructed MSVC map. The original code allocates, inserts
        # and retains all of its module and field nodes after this point.
        sentinel = self.alloc(0x40)
        self.write(sentinel, 'QQQBB', sentinel, sentinel, sentinel, 1, 1)
        self.write(BASE + 0x16ce8, 'QQ', sentinel, 0)
        self.write(BASE + 0x16cb0, 'Q', 1)

    def exchange(self, request, size, output):
        # The original client serializes both the control command and module.
        command, module = self.read(request + 6, 'Hh')
        reply = bytearray(24)
        if command == 21:
            assert size == 34
            self.queries.append(module)
            struct.pack_into('<i', reply, 0, self.info_status.get(module, 0))
            struct.pack_into('<h', reply, 4 + 4, self.info_state)
            struct.pack_into('<H', reply, 4 + 12, self.info_port)
        else:
            assert command == 2 and size == 14
        addr = self.alloc(len(reply))
        self.uc.mem_write(addr, bytes(reply))
        self.write(output, 'Q', addr)
        return 0

    def subscriber(self, obj, _, port):
        self.ports.append(port)
        return obj


class Sdk(Machine):
    def __init__(self, directory, version):
        super().__init__(directory / 'SRanipal.dll', BUILDS[version][0])
        self.client = Client(directory, version)
        self.calls = []
        self.imported(0x10208, success)
        self.imported(0x10218, success)
        self.imported(0x102d0, self.move)
        self.imported(0x10380, success)  # StopModule in Release
        self.hook(BASE + 0x7230, lambda *_: 1)  # Release on Vive Pro Eye
        for operation, slot in [('Register', 0x10360), ('Unregister', 0x10350)]:
            def forward(module, field, handler, op=operation):
                result = self.client.call('ViveSR_' + op + 'Callback', module, field, handler)
                self.calls.append([op, module, field, hex(handler - BASE), result])
                return result
            self.imported(slot, forward)
        # Existing vector capacity isolates push/erase semantics from allocation.
        for slot in (0x16a40, 0x16a28):
            block = self.alloc(128)
            self.write(BASE + slot, 'QQQ', block, block, block + 128)
        self.write(BASE + 0x16a08, 'ii', 14, 12)
        self.write(BASE + 0x16a14, 'i', 11)
        self.write(BASE + 0x16a20, 'BBB', 1, 0, 1)
        self.set_flags(True, True)

    def set_flags(self, ready, prediction):
        self.write(BASE + 0x16a01, 'BB', ready, prediction)

    def step(self, method, version, callback, expected, info, vectors):
        self.calls.clear()
        self.client.queries.clear()
        self.client.ports.clear()
        if method == 'Release':
            status = self.call('Release', 0 if version == 1 else 2)
        else:
            name = method + 'EyeDataCallback' + ('_v2' if version == 2 else '')
            status = self.call(name, callback)
        slots = []
        for slot in (0x16a40, 0x16a28):
            begin, end = self.read(BASE + slot, 'QQ')
            slots.append(list(self.read(begin, 'Q' * ((end - begin) // 8))) if end > begin else [])
        assert (status, self.client.queries, slots) == (expected, info, vectors), (
            method, version, callback, status, self.client.queries, slots, self.calls)
        return dict(operation=method, version=version, callback=callback, status=status,
                    sdk_vectors=slots, client_calls=self.calls.copy(), info_modules=self.client.queries.copy(),
                    subscriber_ports=self.client.ports.copy())


def verify(directory, version):
    rows = {}
    add, remove = 'Register', 'Unregister'
    a, b, other = 0x1010, 0x1020, 0x1030
    for v in (1, 2):
        pred = 12 if v == 1 else 14
        sdk = Sdk(directory, version)
        steps = []
        def step(action, pointer, result, info=(), callbacks=()):
            vectors = [[], []]
            vectors[v-1] = list(callbacks)
            steps.append(sdk.step(action, v, pointer, result, list(info), vectors))
        sdk.set_flags(False, True)
        step(add, 0, -2)
        step(remove, 0, -2)
        sdk.set_flags(True, True)
        step(remove, other, 1)
        sdk.client.info_status[11] = 1011
        step(add, a, 1011, [11])
        sdk.client.info_status = {pred: -17}
        step(add, a, -17, [11, pred])
        sdk.client.info_status.clear()
        sdk.client.info_state = -9
        sdk.client.info_port = 0
        step(add, 0, 0, [pred], [0])
        assert steps[-1]['subscriber_ports'] == [0]
        step(add, 0, 0, callbacks=[0])
        step(add, a, 0, callbacks=[0, a])
        step(add, b, 0, callbacks=[0, a, b])
        step(remove, a, 0, callbacks=[0, b])
        step(remove, other, 0, callbacks=[0, b])
        step(remove, 0, 0, callbacks=[b])
        step(remove, b, 0)
        step(remove, b, 3)
        sdk.set_flags(True, False)
        step(add, a, 0, [11], [a])
        step(remove, a, 0)
        rows[f'v{v}_single_version'] = steps

        sdk = Sdk(directory, version)
        steps = []
        sdk.client.info_status[11] = 1009
        step(add, a, 1009, [11])
        step(remove, a, 1)
        sdk.client.info_status = {pred: 1012}
        step(add, a, 1012, [11, pred])
        step(remove, a, 1)
        assert [call[-1] for call in steps[-1]['client_calls']] == [0, 1]
        step(remove, a, 3)
        assert [call[-1] for call in steps[-1]['client_calls']] == [3]
        sdk.client.info_status.clear()
        step(add, a, 0, [11, pred], [a])
        step(remove, a, 0)
        rows[f'v{v}_retire_after_rejection'] = steps

    sdk = Sdk(directory, version)
    rows['two_versions'] = [
        sdk.step(add, 2, a, 0, [11, 14], [[], [a]]),
        sdk.step(add, 1, a, 0, [12], [[a], [a]]),
        sdk.step(remove, 1, a, 0, [], [[], [a]]),
        sdk.step(remove, 2, a, 3, [], [[], []]),
        # Earlier camera retirement short-circuited modern predictor retirement.
        sdk.step(add, 2, b, 0, [11], [[], [b]]),
        sdk.step('Release', 2, None, 0, [], [[], []]),
    ]
    assert sdk.read(BASE + 0x16a01, 'B') == (1,)
    rows['two_versions'].append(sdk.step('Release', 1, None, 0, [], [[], []]))
    assert sdk.read(BASE + 0x16a01, 'B') == (0,)
    assert rows['two_versions'][-1]['client_calls'] == []

    # A created SDK context can be ready even if no eye module was initialized.
    sdk = Sdk(directory, version)
    sdk.write(BASE + 0x16a20, 'BBBBB', 0, 0, 0, 0, 0)
    sdk.write(BASE + 0x16a14, 'i', 0)
    sdk.set_flags(True, False)
    rows['ready_without_eye_initialization'] = [
        sdk.step(add, 2, a, 0, [0], [[], [a]]),
        sdk.step(remove, 2, a, 0, [], [[], []]),
    ]

    # Observe the lower client's field-level statuses and duplicate handling
    # directly. Seed a master again after DestroyContext to isolate whether
    # the previous registrations were erased by the destruction entrypoint.
    client = Client(directory, version)
    lower = []
    def invoke(name, args, expected, info=()):
        client.queries.clear()
        result = client.call('ViveSR_' + name, *args)
        assert (result, client.queries) == (expected, list(info)), (name, result, client.queries)
        lower.append(dict(operation=name, arguments=list(args), status=result, info_modules=client.queries.copy()))
    invoke('UnregisterCallback', (11, 0, a), 1)
    invoke('RegisterCallback', (11, 0, a), 0, [11])
    invoke('UnregisterCallback', (11, 1, a), 2)
    invoke('UnregisterCallback', (11, 0, b), 3)
    invoke('RegisterCallback', (11, 0, b), 0, [11])
    invoke('RegisterCallback', (11, 0, a), 0)
    invoke('DestroyContext', (), 0)
    invoke('RegisterCallback', (11, 0, a), -2)
    invoke('UnregisterCallback', (11, 0, b), -2)
    client.write(BASE + 0x16cb0, 'Q', 1)
    invoke('RegisterCallback', (11, 0, a), 0)
    invoke('UnregisterCallback', (11, 0, b), 0)
    rows['direct_client_registry'] = lower
    return rows


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('msi_sdk_dir', type=Path)
    parser.add_argument('consumer_sdk_dir', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    results = [verify(directory, version) for directory, version in
               zip((args.msi_sdk_dir, args.consumer_sdk_dir), BUILDS)]
    assert results[0] == results[1]
    data = {
        'method': 'Unicorn executes both original SDK and ViveSR_Client callback exports, client callback maps, and original GetModuleInfo against controlled binary replies.',
        'artifacts': {v: dict(sdk=build[0], client=build[1]) for v, build in BUILDS.items()},
        'rea_consumer_register_static_evidence': 'ev_9a311608886ec2204c5370c7087aed97b4709e825543dbe2f6f43a9ebd0e33a8',
        'cases_per_build': sum(len(cases) for cases in results[0].values()), 'both_builds_equal': True,
        'findings': [
            'With generic SDK readiness clear, all four callback APIs return -2 before inspecting the supplied address.',
            'On the first register per SDK version, the SDK registers the shared camera handler then the enabled version-specific predictor. It appends the caller only when all required calls succeed. The first error returns unchanged.',
            'The lower client queries module information on each new (module, field, handler) tuple. Duplicate handlers succeed from its registry. Module state and the returned port are not checked by the register export.',
            'Additional SDK callbacks, including duplicate and null addresses, are handled by the SDK vector without contacting the client. No null callback is invoked in this test.',
            'Removal erases the matching address first. Every empty version vector requests retirement even if the supplied address was missing. The first client error ends the operation; erased addresses stay erased.',
            'The lower client returns 1 for an unseen module, 2 for an unseen field, and 3 for a missing callback in a known field. The SDK versions share a camera handler with no per-version reference count.',
            'Release drains only the selected nonempty SDK vector. An actual client DestroyContext clears the master but leaves the callback registry populated; after the fixture supplies a new master, an existing handler suppresses a new information query.'],
        'substitutions': ['SDK generic-ready and prediction flags and module handles are seeded. Each SDK vector has preallocated storage for 16 entries.',
                          'CRT locks, logging, heap allocation, memmove, stop-module and cookie verification are in-memory stubs. Release uses a fixed Vive Pro Eye identity.',
                          'Client GetModuleInfo executes its serializer and reply handling with a memory-only exchange. Subscriber construction and destruction are stubbed; no socket, callback delivery, hardware or Windows worker is used.'],
        'cases': results[0],
    }
    args.output.write_text(json.dumps(data, indent=2) + '\n')
    print(f"Verified {data['cases_per_build']} operations on each of two SDK/client pairs")
