#!/usr/bin/env python3
"""Replay the enabled desktop poll's device-dispatch guards and HID read loops."""
import argparse
from contextlib import contextmanager
import json
from pathlib import Path
from types import SimpleNamespace
import struct

from unicorn import Uc, UC_ARCH_X86, UC_HOOK_CODE, UC_MODE_64
from unicorn.x86_const import (
    UC_X86_REG_EAX, UC_X86_REG_ECX, UC_X86_REG_EDI, UC_X86_REG_EDX, UC_X86_REG_R8,
    UC_X86_REG_R13, UC_X86_REG_R14D, UC_X86_REG_R15, UC_X86_REG_RAX, UC_X86_REG_RBP, UC_X86_REG_RBX,
    UC_X86_REG_RCX, UC_X86_REG_RDX, UC_X86_REG_RIP, UC_X86_REG_RSP,
)
from verify_dashboard_agreement import import_call, load_pe
from verify_runtime_eye_settings import branch


DIGEST = 'bec4b3206fdbfdc2a32cb56dd7dbe7a2da3782cfd6b8a99395355918be00f38a'
BASE, RAM = 0x180000000, 0x30000000
SP, BP = RAM+0x18000, RAM+0x18100
BUFFER, RETURN = RAM+0x8000, RAM+0x2000


def machine(pe):
    uc = Uc(UC_ARCH_X86, UC_MODE_64)
    data = pe.get_memory_mapped_image()
    uc.mem_map(BASE, (len(data)+4095) & ~4095)
    uc.mem_write(BASE, data)
    uc.mem_map(RAM, 0x20000)
    return uc


def returned(uc, value):
    sp = uc.reg_read(UC_X86_REG_RSP)
    target, = struct.unpack('<Q', uc.mem_read(sp, 8))
    uc.reg_write(UC_X86_REG_RAX, value & 0xffffffff)
    uc.reg_write(UC_X86_REG_RSP, sp+8)
    uc.reg_write(UC_X86_REG_RIP, target)


def bounded(uc, start, end, count):
    uc.emu_start(start, end, count=count)
    assert uc.reg_read(UC_X86_REG_RIP) == end, f'replay stopped at {uc.reg_read(UC_X86_REG_RIP):x}'


def replay_dispatch(pe):
    uc = machine(pe)
    observed = []
    def call(machine, va, size, context):
        rva = va - BASE
        if rva == 0x7190:
            observed.append('info_probe')
            machine.mem_write(machine.reg_read(UC_X86_REG_RCX), struct.pack('<i', 937))
            returned(machine, info)
        elif rva == 0x8960:
            observed.append('challenge_exchange')
            returned(machine, challenge)
        elif rva == 0x8100:
            observed.append('status_exchange')
            returned(machine, status)
    uc.hook_add(UC_HOOK_CODE, call)
    cases = []
    for info, challenge, status, expected in [(1,0,1,2), (0,-1,1,2), (0,0,-1,2),
                                              (0,0,0,4), (0,0,3,1), (0,0,1,0), (0,0,1,0), (1,0,1,2)]:
        latched_before = uc.mem_read(BASE+0x402c0, 1)[0]
        uc.reg_write(UC_X86_REG_ECX, 1)
        uc.reg_write(UC_X86_REG_EDX, 1)
        uc.reg_write(UC_X86_REG_RSP, SP)
        uc.mem_write(SP, struct.pack('<Q', RETURN))
        observed.clear()
        bounded(uc, BASE+0x9810, RETURN, 80)
        assert uc.reg_read(UC_X86_REG_EAX) == expected
        assert len(observed) == (1 if info else 2 if challenge < 0 else 3)
        latched_after = uc.mem_read(BASE+0x402c0, 1)[0]
        assert latched_after == (latched_before if info else 1)
        uc.mem_write(BUFFER, b'\xcc' * 12)
        uc.reg_write(UC_X86_REG_RCX, BUFFER)
        uc.reg_write(UC_X86_REG_RSP, SP)
        bounded(uc, BASE+0x98b0, RETURN, 20)
        version, reserved, latch_word = struct.unpack('<iII', uc.mem_read(BUFFER, 12))
        assert uc.reg_read(UC_X86_REG_RAX) == BUFFER
        assert (version, reserved, latch_word) == (937 if latched_after else -1, 0, latched_after)
        cases.append(dict(probe_result=info, challenge_result=challenge, final_status=status,
                          latch_before=latched_before, latch_after=latched_after,
                          get_info_version=version, get_info_enabled=bool(latch_word),
                          calls=observed.copy(), exported_status=expected))
    return cases


SERIAL = b'SRANIPAL-FIXTURE'


def reports(entries):
    """None models a full Windows read timeout with an untouched input buffer."""
    return [None if entry is None else
            (b'\x03\xd0\x2c' if entry[0] else bytes(3)) + bytes(58) +
            struct.pack('<BH', entry[1], 900+i)
            for i, entry in enumerate(entries)]


def original_keepalive_payload(uc, nonce):
    # Execute the CRC helper twice using the nonce actually selected by the
    # challenge loop, then run its original 56-byte payload builder.
    crc = 0
    for data in (SERIAL, nonce):
        uc.mem_write(BUFFER, data)
        uc.reg_write(UC_X86_REG_RCX, crc)
        uc.reg_write(UC_X86_REG_RDX, BUFFER)
        uc.reg_write(UC_X86_REG_R8, len(data))
        bounded(uc, BASE+0x14f0, BASE+0x1534, 1000)
        crc = uc.reg_read(UC_X86_REG_EAX)
    uc.reg_write(UC_X86_REG_R15, crc)
    bounded(uc, BASE+0x96c4, BASE+0x9711, 100)
    return bytes(uc.mem_read(SP+0x50, 56))


def replay_hid(pe, *, block, replies):
    # Seed the stack locals at the report builder's output. Other checks cover
    # report contents/CRC. Here the actual sender, reader, and report-counting
    # code execute with simulated unbuffered Windows API returns.
    uc = machine(pe)
    imports = {name: RAM + i*16 for i, name in enumerate(
               ('HidD_SetFeature', 'ReadFile', 'CreateEventW', 'WaitForSingleObject', 'CancelIo', 'CloseHandle'), 1)}
    for desc in pe.DIRECTORY_ENTRY_IMPORT:
        for entry in desc.imports:
            name = (entry.name or b'').decode()
            if name in imports:
                uc.mem_write(entry.address, struct.pack('<Q', imports[name]))
    uc.reg_write(UC_X86_REG_RSP, SP)
    uc.reg_write(UC_X86_REG_RBP, BP)
    uc.reg_write(UC_X86_REG_RBX, BUFFER)
    uc.reg_write(UC_X86_REG_R13, 0)
    uc.reg_write(UC_X86_REG_EDI, 0)
    sent, cancelled = 0, 0
    reads, deadlines, accepted = [], [], []
    def hook(machine, address, size, context):
        nonlocal sent, cancelled
        if address == imports['HidD_SetFeature']:
            assert machine.reg_read(UC_X86_REG_RCX) == 41 and machine.reg_read(UC_X86_REG_R8) == 64
            sent += 1
            returned(machine, 1)
        elif address == imports['ReadFile']:
            assert machine.reg_read(UC_X86_REG_RCX) == 41 and machine.reg_read(UC_X86_REG_R8) == 64
            report = replies[len(reads)]
            if report is not None:
                machine.mem_write(machine.reg_read(UC_X86_REG_RDX), report)
            reads.append(report)
            returned(machine, int(report is not None))
        elif address == imports['WaitForSingleObject']:
            deadlines.append(machine.reg_read(UC_X86_REG_EDX))
            returned(machine, 0x102 if reads[-1] is None else 0)
        elif address in (BASE+0x943c, BASE+0x8852):
            accepted.append(bytes(machine.mem_read(BUFFER, 64)))
        elif address == imports['CancelIo']:
            cancelled += 1
            returned(machine, 1)
        elif address in (imports['CreateEventW'], imports['CloseHandle']):
            returned(machine, 1)
        elif address == BASE+0x26710:  # cookie check in the overlapped read helper.
            returned(machine, 0)
    uc.hook_add(UC_HOOK_CODE, hook)
    if block == 'challenge':
        uc.mem_write(BP+0x198, struct.pack('<Q', 41))
        uc.reg_write(UC_X86_REG_RCX, BP+0x190)
        uc.reg_write(UC_X86_REG_RDX, BUFFER)
        bounded(uc, BASE+0x93e0, BASE+0x945b, 5000)
        assert sent == 1 and len(accepted) == 10
        nonce, = struct.unpack('<H', uc.mem_read(BP+0x158,2))
        assert struct.pack('<H', nonce) == accepted[-1][62:]
        payload = original_keepalive_payload(uc, accepted[-1][62:])
        # Replay the second sender with its handle. The payload above was
        # checked at its builder boundary, prior to Windows C++ packet storage.
        uc.reg_write(UC_X86_REG_RCX, BP+0x190)
        uc.reg_write(UC_X86_REG_RDX, BUFFER)
        bounded(uc, BASE+0x975e, BASE+0x9763, 30)
        assert sent == 2
        result = {'nonce_from_matching_report': nonce, 'keepalive_payload_hex': payload.hex()}
    else:
        uc.mem_write(BP+0x258, struct.pack('<Q',41))
        bounded(uc, BASE+0x8777, BASE+0x886f, 5000)
        value = uc.reg_read(UC_X86_REG_R14D)
        assert sent == 1 and value == accepted[-1][61]
        result = {'final_status_byte': value}
    assert len(reads) == len(replies) and deadlines == [10000]*len(reads)
    assert cancelled == reads.count(None)
    return dict(phase=block, matched_reads=len(accepted), ignored_reads=len(reads)-len(accepted),
                wait_timeouts=reads.count(None),
                SetFeature_calls=sent, per_read_wait_timeout_ms=10000, **result)


def replay_reply_discovery(pe):
    # The challenge starts with r14 = -1. Discovery failure branches past the
    # only zero assignment on the successful send path, to the common return.
    assert pe.get_data(0x8a01, 4) == bytes.fromhex('49 83 ce ff')
    assert branch(pe, 0x95f8, b'\xe8') == 0x24f30
    traces = []
    for found in (False, True):
        uc = machine(pe)
        calls = []
        def hook(machine, address, size, context):
            if address == BASE+0x24f30:
                calls.append('discover')
                returned(machine, int(found))
            elif address in (BASE+0x24ae0, BASE+0xc680, BASE+0x1550, BASE+0x98d0):
                returned(machine, 0)  # C++ cleanup
        uc.hook_add(UC_HOOK_CODE, hook)
        uc.reg_write(UC_X86_REG_RSP, SP)
        uc.reg_write(UC_X86_REG_RBP, BP)
        uc.reg_write(UC_X86_REG_R14D, 0xffffffff)
        bounded(uc, BASE+0x95f8, BASE+(0x9636 if found else 0x97b1), 100)
        assert calls == ['discover']
        if not found:
            assert uc.reg_read(UC_X86_REG_EAX) == 0xffffffff
        traces.append(dict(interface_found=found, reaches_response_builder=found,
                           challenge_error=None if found else -1))
    return traces


def replay_linux(challenge, final, *, missing_reply_interface=False):
    from sranipal_linux.desktop_eye_power import DesktopEyePower

    clock = 0.
    opened, closed, writes = [], [], []
    phase_order = ('info', 'challenge', 'reply', 'final_status')
    @contextmanager
    def open_hid(port, serial):
        phase = phase_order[len(opened)]
        opened.append(phase)
        assert (port, serial) == ('fixture-port', SERIAL)
        if phase == 'reply' and missing_reply_interface:
            raise OSError('fixture: reply interface disappeared')
        source = iter(challenge if phase == 'challenge' else final if phase == 'final_status' else ())
        def read(deadline):
            nonlocal clock
            report = next(source, None)
            if report is None:
                clock = deadline
            return report
        try:
            yield SimpleNamespace(read_eye_info=lambda: bytes(64), read=read,
                                  send_feature=lambda data: writes.append((phase, data)))
        finally:
            closed.append(phase)

    owner = DesktopEyePower('fixture-port', SERIAL, opener=open_hid, clock=lambda: clock)
    try:
        result = owner.signal(lambda: False)
        stats = owner.status_snapshot()
    finally:
        owner.close()
    assert closed == (opened[:-1] if missing_reply_interface else opened)
    assert (stats['power_exchanges'], stats['last_power_result']) == (1, result)
    return result, stats, writes, opened, clock


def compare_linux(pe, dispatch):
    from sranipal_linux.eye_hid import build_status_request

    challenge = reports([(False, 99)] + [(True, i) for i in range(10)])
    query = build_status_request(backend='python')
    win_challenge = replay_hid(pe, block='challenge', replies=challenge)
    nonce = win_challenge['nonce_from_matching_report']
    payload = bytes.fromhex(win_challenge['keepalive_payload_hex'])
    expected_writes = [('challenge', query), ('reply', query[:4]+payload+bytes(4)), ('final_status', query)]

    def exported(challenge_result, status):
        return next(case['exported_status'] for case in dispatch if case['probe_result'] == 0
                    and case['challenge_result'] == challenge_result and case['final_status'] == status)

    trials, loops = [], [win_challenge]
    for name, entries in [('ready', [(False, 3), (True, 0), (True, 1)]),
                          ('ten zero statuses', [(True, 0)] * 10),
                          ('other nonzero status', [(True, 3)])]:
        final = reports(entries)
        win_final = replay_hid(pe, block='final_status', replies=final)
        loops.append(win_final)
        result, stats, writes, opened, _ = replay_linux(challenge, final)
        counts = tuple(win_challenge[key] + win_final[key] for key in ('matched_reads', 'ignored_reads', 'SetFeature_calls'))
        assert counts == (stats['valid_status_reports'], stats['ignored_reports'], len(writes))
        assert writes == expected_writes
        assert (stats['status_requests_sent'], stats['keepalive_responses_sent']) == (2, 1)
        assert result == exported(0, win_final['final_status_byte'])
        trials.append(dict(trial=name, matched_reports=counts[0], ignored_reports=counts[1],
                           feature_writes=counts[2], nonce=nonce, keepalive_payload_matched=True,
                           linux_opens=opened, exported_result=result))

    # A timed-out Windows read cancels I/O but the report-matching block
    # inspects the last 64-byte buffer anyway. Linux counts only fresh input.
    silent = reports([(True, 0)] + [None] * 9)
    timeout_trials = []
    for phase in ('challenge', 'final_status'):
        retained = replay_hid(pe, block=phase, replies=silent)
        assert retained['matched_reads'] == 10 and retained['wait_timeouts'] == 9
        if phase == 'challenge':
            assert retained['nonce_from_matching_report'] == 900
            result, stats, writes, _, elapsed = replay_linux(silent, reports([(True, 1)]))
            windows_result, linux_count, sent = exported(0, 1), 1, expected_writes[:1]
        else:
            assert retained['final_status_byte'] == 0
            result, stats, writes, _, elapsed = replay_linux(challenge, silent)
            windows_result, linux_count, sent = exported(0, 0), 11, expected_writes
        assert (result, stats['valid_status_reports'], elapsed, writes) == (2, linux_count, 10., sent)
        timeout_trials.append(dict(phase=phase, windows_matches_in_phase=10, windows_untouched_buffer_waits=9,
                                   windows_export_with_scripted_final_status=windows_result,
                                   linux_fresh_matches_in_phase=1, linux_wait_seconds=elapsed, linux_export=result))

    gate = replay_reply_discovery(pe)
    result, stats, writes, opened, _ = replay_linux(challenge, (), missing_reply_interface=True)
    assert (writes, opened, result) == (expected_writes[:1], ['info', 'challenge', 'reply'], exported(-1, 1))
    return {'isolated_HID_loops': loops, 'complete_report_comparison': trials,
            'reply_interface_discovery': {'original': gate, 'windows_missing_reply_export': exported(-1, 1),
                                          'linux_missing_reply_export': result,
                                          'linux_feature_writes_before_error': len(writes)},
            'timeout_buffer_comparison': timeout_trials}


def verify(root):
    pe = load_pe(root/'eye_camera_device/vive_pro_eye/libEChipConnection.dll', DIGEST)
    exports = {s.name.decode(): s.address for s in pe.DIRECTORY_ENTRY_EXPORT.symbols}
    assert exports['EnableEyeFeature'] == 0x9810 and exports['GetInfo'] == 0x98b0
    for site, expected in [(0x9833,0x7190), (0x9860,0x8960), (0x9869,0x8100),
                           (0x93e0,0x25290), (0x975e,0x25290)]:
        assert branch(pe, site, b'\xe8') == expected
    assert branch(pe, 0x98b8, b'\x8b\x05') == 0x3d0b0
    assert branch(pe, 0x98c0, b'\x0f\xb6\x05') == 0x402c0
    import_call(pe, 0x7843, 'HidD_GetFeature')
    import_call(pe, 0x252ab, 'HidD_SetFeature')
    import_call(pe, 0x878d, 'HidD_SetFeature')
    dispatch = replay_dispatch(pe)
    comparison = compare_linux(pe, dispatch)
    return {'libEChipConnection.dll_sha256': DIGEST,
            'rea_imports': 'ev_651aea103f29712f309adff3a938924477c26fa2157a38e32eb7685eadf6474f',
            'mode_1_dispatch': dispatch, **comparison,
            'observed': [
                'Every mode-1 entry calls the synchronous info probe. A nonzero probe result exits before the two send phases. On success the identifier written by the probe and a 1 latch are cached for GetInfo before the challenge starts. No time or prior-latch test skips a repeated successful call.',
                'The challenge helper requests a nonce, counts ten matching status reports, and constructs a response using the last matching nonce. Ignored reports do not advance the counter. The final status helper sends a follow-up query and stops on the first nonzero status or ten matching zero statuses.',
                'The monitor waits two seconds after its synchronous work. Per-read overlapped waits allow ten seconds; completion at a fixed 0.5 Hz is not guaranteed.',
            ], 'limits': 'Dispatch, discovery branch, read loops and CRC/payload assembly are isolated original instruction blocks. Discovery outcomes, serial and Win32 I/O are scripted. Linux uses an injected descriptor and clock. The initial query uses the separately verified defined bytes from eye-hid-status-request-verification.json. Reserved Windows query bytes, real discovery, device acceptance and elapsed physical times were not compared.'}


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('root', type=Path)
    print(json.dumps(verify(cli.parse_args().root), indent=2))
