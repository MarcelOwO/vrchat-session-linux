#!/usr/bin/env python3
"""Verify recovered target constants and their original CIL use, without execution."""
import argparse,hashlib,json,struct
from pathlib import Path
from sranipal_linux.calibration_targets import WINDOWS_FIVE_TARGETS

EXPECTED='44428ef98873c7fc2122173e8108fe138847821d03b3a8b3390f541d2afacf79'
def verify(path):
    import pefile
    data=Path(path).read_bytes()
    if hashlib.sha256(data).hexdigest()!=EXPECTED:raise ValueError('Unexpected calibration assembly')
    pe=pefile.PE(data=data)
    def il(rva,size,expected):
        header=pe.get_data(rva,12)
        flags,_,length,_=struct.unpack('<HHII',header)
        if flags>>12!=3 or length!=size:raise ValueError('Unexpected CIL method header')
        body=pe.get_data(rva+12,size)
        if hashlib.sha256(body).hexdigest()!=expected:raise ValueError('Unexpected CIL method body')
        return body
    ctor=il(33696,153,'6a5b150548a0e6f6e62592dfc13fa8bbebe7a3045facef0064dcafaa7938d589')
    coroutine=il(39748,1289,'ece87e1ad5f058f3dfdf8adc1455b38f61298663b25ff2e2db217cb6c4f711ff')
    points=[]
    for i in range(5):
        positions=[14+i*27+j*5 for j in range(3)]
        if any(ctor[pos]!=0x22 for pos in positions):raise ValueError('Unexpected target instruction')
        points.append(tuple(struct.unpack_from('<f',ctor,pos+1)[0] for pos in positions))
    if tuple(points)!=WINDOWS_FIVE_TARGETS:raise AssertionError('Recovered target coordinates differ')
    # Both the animation and collection paths load the same static array,
    # index it, and call their respective methods.
    animation=bytes.fromhex('7e7a010004027b0c020004a3410000016f53010006')
    collect=bytes.fromhex('7e7a010004027b0c020004a3410000012890010006')
    if coroutine[749:749+len(animation)]!=animation or coroutine[803:803+len(collect)]!=collect:
        raise AssertionError('Unexpected original target use')
    # MoveNext resumes after WaitForAnimation, collects, latches any nonzero
    # reply, runs the outro and advances to the next target. After the loop
    # the failure branch at IL 1006 jumps past ComputeAndApply and Stop.
    instructions = {
        714: '167d0b020004', 765: '6f530100060207286a010006',
        911: '7bfe01000416fe03607d0b020004', 931: '6f540100060207286a010006',
        970: '175813040211047d0c020004027b0c0200047e7a0100048e693ffffeffff',
        1000: '027b0b0200043ae7000000', 1022: '2891010006',
        1116: '2d7c', 1129: '2892010006', 1264: '288c010006',
    }
    for offset, encoded in instructions.items():
        expected = bytes.fromhex(encoded)
        if coroutine[offset:offset+len(expected)] != expected:
            raise AssertionError(f'Unexpected calibration control flow at IL {offset}')
    finish = il(38496, 209, 'acaf473eb0e5ffb2b14f4330f90600c841b66084a03eaf52b2f0744b92aade25')
    if (coroutine[1242:1259] != bytes.fromhex('07027b070200047bfe0100047d79010004')
            or pe.get_data(33589, 8) != bytes.fromhex('1e027b790100042a')
            or finish[192:207] != bytes.fromhex('7e730100046f65010006281b00000a')):
        raise AssertionError('Windows calibration result no longer flows from the processor to Application.Quit')
    for offset, expected in {
        41: '28610100062c4e', 54: '7b93010004176f1d00000a',
        65: '28030000066f06000006', 76: '2200004040732801000a',
        113: '7b91010004166f1d00000a', 132: '7b94010004176f1d00000a',
        144: '2200004040732801000a', 181: '7b91010004166f1d00000a',
    }.items():
        if not finish[offset:].startswith(bytes.fromhex(expected)):
            raise AssertionError(f'Unexpected result presentation at IL {offset}')
    ready = il(31300,86,'e35dcb95f37ba673909bd0b6214089ae10c4b54816c28948413fe9426533d6ed')
    ready_update = pe.get_data(31398+1,60)
    dashboard = pe.get_data(8497+1,29)
    if (hashlib.sha256(ready_update).hexdigest() != 'ab3f6817cfc86effdd0faa0da11eb0b6dc3da47ae7c7b4fc40e5d74f0dc77282'
            or ready[11:17] != bytes.fromhex('166f1d00000a')
            or ready_update[24:31] != bytes.fromhex('220000803f361c')):
        raise AssertionError('Ready stage transition changed')
    if (hashlib.sha256(dashboard).hexdigest() != 'fc2bcb2abc297460d82fa675b1dcded92ac8083a0aa5c19f2e85d9ceefba0e97'
            or dashboard[18:23] != bytes([0x20])+struct.pack('<i',2002)):
        raise AssertionError('Dashboard activation result changed')
    running = il(38288,171,'9c05011c2702e84112c59de48e1460810c3650344e92c54bcb9d39f378852f19')
    if (pe.get_data(31480+1,33) != bytes.fromhex(
            '28640100067e730100046f6601000628050100060228230100066f1e00000a262a')
            or running[41:58] != bytes.fromhex('077b620100047b92010004176f1d00000a')
            or running[59:69] != bytes.fromhex('2200000040732801000a')
            or running[96:114] != bytes.fromhex('7b92010004166f1d00000a28620100062c1e')
            or running[126:142] != bytes.fromhex('077b6201000473250100066f28010006')):
        raise AssertionError('Unexpected running hint or transition to Finish')
    height = il(36124, 992, '03e181903bbefb4386343405b7096784db3d61ce206eb6bb8444ec8be6b1c431')
    spacing = il(37152, 1101, 'f85f5cfe9fec434a92aa1ae820c5e9a8ee9da5b691e7198aadcad2a079675caa')
    def constants(body, offsets):
        if any(body[at] != 0x22 for at in offsets):
            raise AssertionError('Expected float32 literal at fitting instruction')
        return [struct.unpack_from('<f', body, at + 1)[0] for at in offsets]
    # Both eyes use GetValidity but the IPD coroutine asks for origin (0)
    # while reading pupil X, and the HMD coroutine asks for position (4).
    if (height[64:70] != height[86:92] or height[64:70] != bytes.fromhex('1a28be000006')
            or spacing[76:82] != spacing[98:104] or spacing[76:82] != bytes.fromhex('1628be000006')):
        raise AssertionError('Unexpected SDK validity selection for fitting')
    height_start = il(30444, 242, 'aa35bcc75842ec3006f52de1eb8a0ee5d377e9e02eba2ef92492a98d766b4407')
    ipd_start = il(30896, 164, 'd2af74b3f3b4ab5a1ed7ef4f97106493672c80778cabdcfdb99853c2db07a0c5')
    # Extract the fields passed to GameObject.SetActive in each state branch.
    fields = {0x181:'height_white', 0x182:'height_blue', 0x183:'up', 0x184:'down',
              0x185:'height_check', 0x186:'height_progress', 0x187:'ipd_progress',
              0x18a:'clockwise', 0x18b:'counterclockwise', 0x18c:'ipd_white',
              0x18d:'ipd_blue', 0x18e:'ipd_check'}
    def visibility(code):
        changes = {}
        for at in range(len(code)-10):
            if code[at] == 0x7b and code[at+5] in (0x16, 0x17) and code[at+6:at+11] == bytes.fromhex('6f1d00000a'):
                token, = struct.unpack_from('<I', code, at+1)
                changes[fields[token-0x04000000]] = code[at+5] == 0x17
        return changes

    reference_display = {}
    set_position = bytes.fromhex('6fc900000a')
    for stage, start, body, validity_branches, writes, success, missing, debounce, end_tick in (
            ('height', height_start[57:119], height, (70,92), [220,243], 768,820,844,902),
            ('ipd', ipd_start[40:102], spacing, (82,104), [394,454], 840,895,919,1011)):
        if [i for i in range(len(body)) if body.startswith(set_position, i)] != writes:
            raise AssertionError(f'Unexpected {stage} marker movement')
        for branch in validity_branches:
            if body[branch] != 0x39 or branch + 5 + struct.unpack_from('<i',body,branch+1)[0] != missing:
                raise AssertionError(f'{stage} validity failure no longer skips both marker writes')
        if body[debounce+5] != 0x36 or debounce+7+body[debounce+6] != end_tick:
            raise AssertionError(f'Unexpected {stage} debounce branch')
        reference_display[stage] = {
            'initial_visibility_changes': visibility(start), 'valid_position_writes_il': writes,
            'missing_data_entry_il': missing, 'missing_data_debounce_seconds': constants(body, [debounce])[0],
            'missing_data_visibility_changes': visibility(body[missing:end_tick]),
            'completion_visibility_changes': visibility(body[success:missing]),
        }
    fitting = {
        'rea_members': 'ev_5ff42730a0e50f9d1b882a052ae196a3e2f618d823268db25d82936e3a6dc63c',
        'height_method_il_sha256': hashlib.sha256(height).hexdigest(),
        'ipd_method_il_sha256': hashlib.sha256(spacing).hexdigest(),
        'height_lower_upper_exclusive': constants(height, [260, 249]),
        'height_marker_scale_and_subtracted_offset': constants(height, [159,165]),
        'ipd_scale_lower_upper_mm_and_tolerance': constants(spacing, [177, 190, 217, 256]),
        'height_debounce_hold_transition_seconds': constants(height, [316, 758, 931]),
        'ipd_debounce_hold_transition_seconds': constants(spacing, [499, 830, 1040]),
        'marker_display': reference_display,
        'source': 'Static Unity coroutine operands and control flow. No device or Unity execution.',
    }
    return {'assembly_sha256':EXPECTED,'cctor_il_sha256':hashlib.sha256(ctor).hexdigest(),
            'coroutine_il_sha256':hashlib.sha256(coroutine).hexdigest(),
            'points':points,'target_array_shared_with_animation_and_collect':True,
            'headset_fitting': fitting,
            'target_loop':{'intro_wait':772,'collect':819,'latch_nonzero_result':919,
                           'outro_wait':938,'next_target_branch':995,'error_branch_to_cleanup':1006,
                           'compute':1022,'stop_after_success':1129,'release':1264},
            'target_loop_rea_evidence':'ev_c625394fa1747e1c2ddff1c3038758d4c23932bdd2422324bb3fd1a84f130839',
            'running_hint':{'processor_starts_before_hint_coroutine':True,
                            'duration_seconds':struct.unpack_from('<f',running,60)[0],
                            'checks_completion_after_hiding_hint':True,'finish_transition_il':132},
            'ready_hidden_seconds':1, 'running_dashboard_quit_status':2002,
            'finish_result':{'method_il_sha256': hashlib.sha256(finish).hexdigest(),
                             'display_seconds_success_failure':[struct.unpack_from('<f',finish,i)[0] for i in (77,145)],
                             'visible_result_fields':['success','failed'],'hidden_after_wait':'instructionBoard',
                             'success_callback_il':70, 'success_flag_separate_from_exit_status':True,
                             'managed_members_evidence':'ev_d86e7b3362a0670c0d5afc3bbe48dd22137563729f6eeac15b58b1640be2a53d',
                             'getter_il':197,'application_quit_il':202,
                             'rea_evidence':'ev_e631e4bd6d97cd3c8fe0d18431cd97ae1076e44ba2776b60597f52f63aacbf2c'},
            'rea_evidence':'ev_6ada73431ec206c9086a99546b70a03090748b4879dcfff06d8f72d9785dec60',
            'openvr_coordinate_mapping_verified':False,'hardware_verified':False}
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('assembly',type=Path);p.add_argument('--output',type=Path,required=True)
    a=p.parse_args();result=verify(a.assembly);a.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
