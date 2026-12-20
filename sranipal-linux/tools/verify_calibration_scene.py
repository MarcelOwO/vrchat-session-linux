#!/usr/bin/env python3
"""Inspect the known Unity calibration scene's initial camera hierarchy."""
import argparse,hashlib,json,struct
from pathlib import Path

EXPECTED='9609c335b7b5fa762f69dad8f4fdc84415c43a5d8bec196b5d9b31f09c4acb3c'
GLOBAL='c1c57afad36e2d700bd95a7ac12cb7c7018023ddea9ec8bc266c3e5617c30845'
SHARED='0a73691ce60edfefef53195849fc36b88059b7c0a4cdcffd764f8e712ba192b1'
def read_objects(path,expected):
    data=Path(path).read_bytes()
    if hashlib.sha256(data).hexdigest()!=expected:raise ValueError('Unexpected Unity asset')
    metadata,size,version,start=struct.unpack_from('>4I',data)
    if version!=19 or size!=len(data):raise ValueError('Unexpected serialized scene format')
    p=20;p=data.index(b'\0',p)+1;p+=5
    count=struct.unpack_from('<I',data,p)[0];p+=4;types=[]
    for _ in range(count):
        cls=struct.unpack_from('<i',data,p)[0];script=struct.unpack_from('<h',data,p+5)[0]
        p+=7+(16 if cls==114 and script>=0 else 0)+16;types.append(cls)
    count=struct.unpack_from('<I',data,p)[0];p+=4;objects={}
    for _ in range(count):
        p=(p+3)&~3;identity,offset,length,kind=struct.unpack_from('<qIIi',data,p);p+=20
        objects[identity]=(types[kind],data[start+offset:start+offset+length])
    return version,data[:start],objects

DEFAULT_RESOURCES='f9bc5c12e1812045b4590e8dfe2f8d4ddd51b62b21ef1ab8d6677b5d1bc85f14'

def verify(path,global_assets,shared_assets):
    version,metadata,objects=read_objects(path,EXPECTED)
    _,_,global_objects=read_objects(global_assets,GLOBAL)
    _,shared_metadata,shared_objects=read_objects(shared_assets,SHARED)
    names={};transforms={}
    for identity,(kind,body) in objects.items():
        if kind==1:
            n=struct.unpack_from('<I',body)[0];q=4+n*12+4;length=struct.unpack_from('<I',body,q)[0]
            names[identity]=body[q+4:q+4+length].decode('utf-8')
        elif kind==4:
            owner=struct.unpack_from('<iq',body)[1]
            rotation=struct.unpack_from('<4f',body,12);position=struct.unpack_from('<3f',body,28);scale=struct.unpack_from('<3f',body,40)
            children=struct.unpack_from('<I',body,52)[0];parent=struct.unpack_from('<iq',body,56+children*12)[1]
            transforms[identity]={'object':owner,'parent_transform':parent,'position':position,'rotation':rotation,'scale':scale}
    chain=[];current=73
    while current:
        item=transforms[current];chain.append({'transform':current,'name':names[item['object']],**item})
        current=item['parent_transform']
        if len(chain)>16:raise ValueError('Unexpected scene hierarchy')
    if [item['name'] for item in chain]!=['Calibration_Camera','Calibration_Rig','SRanipal_Eye_Calibration']:
        raise AssertionError('Unexpected calibration camera hierarchy')
    if any(item['position']!=(0.,0.,0.) or item['rotation']!=(0.,0.,0.,1.) or item['scale']!=(1.,1.,1.) for item in chain):
        raise AssertionError('Unexpected initial camera transform')
    # Animator component's script and prefab references are local PPtrs into
    # the two scene external assets. Hashes bind both referenced files.
    script_kind,script=global_objects[138];anim_kind,anim=objects[180]
    if script_kind!=115 or b'SRanipal_CalibrationAnimator' not in script or anim_kind!=114:
        raise AssertionError('Animator script identity differs')
    if metadata.find(b'globalgamemanagers.assets')<0 or metadata.find(b'sharedassets0.assets')<0:
        raise AssertionError('Scene external asset names differ')
    if struct.unpack_from('<iq',anim,16)!=(1,138) or struct.unpack_from('<iq',anim,32)!=(2,624):
        raise AssertionError('Animator references differ')
    go_kind,go=shared_objects[624];transform_kind,transform=shared_objects[625]
    components=struct.unpack_from('<I',go)[0];name_offset=4+components*12+4
    name_len=struct.unpack_from('<I',go,name_offset)[0]
    name=go[name_offset+4:name_offset+4+name_len].decode('utf-8')
    if go_kind!=1 or name!='FocusPoint' or transform_kind!=4 or struct.unpack_from('<iq',transform)[1]!=624:
        raise AssertionError('Focus point prefab identity differs')
    children=struct.unpack_from('<I',transform,52)[0];parent=struct.unpack_from('<iq',transform,56+children*12)[1]
    pos=struct.unpack_from('<3f',transform,28);rot=struct.unpack_from('<4f',transform,12);scale=struct.unpack_from('<3f',transform,40)
    if parent!=0 or pos!=(0.,0.,0.) or rot!=(0.,0.,0.,1.):raise AssertionError('Unexpected focus prefab transform')
    # The focus object's MeshFilter references Unity's built-in sphere submesh.
    if struct.unpack_from('<iq',go,16)!=(0,627) or shared_objects[627][0]!=33:
        raise AssertionError('Unexpected focus mesh filter')
    if struct.unpack('<iqiq',shared_objects[627][1])!=(0,624,2,10207):
        raise AssertionError('Unexpected focus mesh reference')
    if b'library/unity default resources' not in shared_metadata:
        raise AssertionError('Missing built-in mesh resource')
    _,_,resources=read_objects(Path(path).parent/'Resources/unity default resources',DEFAULT_RESOURCES)
    kind,mesh=resources[10207]
    if kind!=43 or mesh[:10]!=b'\x06\x00\x00\x00Sphere' or struct.unpack_from('<I',mesh,12)!=(1,):
        raise AssertionError('Unexpected built-in mesh')
    center=struct.unpack_from('<3f',mesh,40)
    extents=struct.unpack_from('<3f',mesh,52)
    if center!=(0.,0.,0.) or extents!=(.5,.5,.5):
        raise AssertionError('Unexpected focus mesh bounds')
    from sranipal_linux.calibration_targets import WINDOWS_FOCUS_DIAMETER
    diameter=2*extents[0]*scale[0]
    if diameter!=WINDOWS_FOCUS_DIAMETER:
        raise AssertionError('Presenter width differs from source mesh diameter')
    from sranipal_linux.calibration_fit import IPD_HANDLE_CURVE
    visual_kind, visual = objects[179]
    visual_script_kind, visual_script = global_objects[164]
    if (visual_kind != 114 or struct.unpack_from('<iq', visual, 16) != (1,164)
            or visual_script_kind != 115 or b'SRanipal_CalibrationVisualizer' not in visual_script
            or len(visual) != 420 or struct.unpack_from('<I', visual, 308)[0] != 3):
        raise AssertionError('Unexpected calibration visualizer or curve length')
    keys = []
    for index in range(3):
        t, value, incoming, outgoing, weighted, _, _ = struct.unpack_from('<4fi2f', visual, 312 + index*28)
        if weighted != 0 or incoming != outgoing:
            raise AssertionError('Unexpected handle curve tangent mode')
        keys.append((t, value, incoming))
    if tuple(keys) != IPD_HANDLE_CURVE or struct.unpack_from('<ii', visual, 396) != (2,2):
        raise AssertionError('Linux IPD handle curve or clamp mode differs from the scene')
    from sranipal_linux.calibration_fit import INITIAL_HEIGHT_POSITION
    initial_positions = {}
    for name, offset, rect in (('HMD_White',68,148), ('HMD_Blue',80,164),
                               ('Handle_White',200,143), ('Handle_Blue',212,147)):
        owner = struct.unpack_from('<iq',visual,offset)
        kind, data = objects[rect]
        if kind != 224 or owner != struct.unpack_from('<iq',data) or names[owner[1]] != name:
            raise AssertionError(f'Unexpected {name} marker transform')
        initial_positions[name] = struct.unpack_from('<3f',data,28)
    if (any((initial_positions[name][1]+16)/80 != INITIAL_HEIGHT_POSITION for name in ('HMD_White','HMD_Blue'))
            or any(initial_positions[name][0] != 0 for name in ('Handle_White','Handle_Blue'))):
        raise AssertionError('Fitting marker initial positions differ from the scene')
    hint_kind, hint = objects[197]
    if (struct.unpack_from('<iq',visual,272) != (0,33) or names[33] != 'Hint'
            or hint_kind != 114 or struct.unpack_from('<iq', hint) != (0,33)
            or struct.unpack_from('<I',hint,252) != (16,) or hint[256:272] != b'Look at the dot.'):
        raise AssertionError('Unexpected calibration running hint')
    result_boards = {}
    if struct.unpack_from('<iq', visual, 260) != (0,30) or names[30] != 'Instruction':
        raise AssertionError('Unexpected completion board parent')
    for offset, state, go_id, rect, text_rect, text_owner, text_id, badge in (
            (284,'Success',29,149,159,43,205,445), (296,'Failed',31,150,138,7,175,423)):
        if struct.unpack_from('<iq',visual,offset) != (0,go_id) or names[go_id] != state:
            raise AssertionError('Result GameObject no longer matches the visualizer')
        def rect_values(identity):
            kind,raw = objects[identity]
            if kind != 224:
                raise AssertionError('Expected a result RectTransform')
            count, = struct.unpack_from('<I',raw,52)
            owner = struct.unpack_from('<iq',raw)[1]
            parent = struct.unpack_from('<iq',raw,56+12*count)[1]
            return owner, parent, struct.unpack_from('<3f',raw,28), struct.unpack_from('<2f',raw,92+12*count)
        owner, parent, position, size = rect_values(rect)
        if (owner, parent, size) != (go_id,156,(658.,519.)) or rect_values(text_rect)[:2] != (text_owner,rect):
            raise AssertionError('Unexpected result board hierarchy')
        kind, raw = objects[text_id]
        if kind != 114 or struct.unpack_from('<iq',raw) != (0,text_owner):
            raise AssertionError('Unexpected result text component')
        length, = struct.unpack_from('<I',raw,252)
        title = raw[256:256+length].decode('ascii')
        color = tuple(round(255*c) for c in struct.unpack_from('<4f',raw,44))
        sprite_kind, sprite = shared_objects[badge]
        length, = struct.unpack_from('<I',sprite,0)
        sprite_name = sprite[4:4+length].decode('ascii')
        if sprite_kind != 213 or (title,color,sprite_name) != ({
                'Success': ('Calibration Successful!',(86,217,246,255),'checked'),
                'Failed': ('Calibration Failed!',(222,45,45,255),'error')}[state]):
            raise AssertionError('Unexpected completion label, color or badge')
        result_boards[state] = dict(game_object=go_id, text=title, text_rgba=color, badge=sprite_name,
                                    size_canvas_pixels=size, local_position=position)
    return {'scene_sha256':EXPECTED,'scene_version':version,'initial_camera_chain':chain,
            'global_assets_sha256':GLOBAL,'shared_assets_sha256':SHARED,
            'animator_script_id':138,'animator_component_id':180,
            'focus_prefab':{'object':624,'transform':625,'parent_transform':parent,'position':pos,'rotation':rot,'scale':scale},
            'running_hint':hint[256:272].decode('ascii'),
            'completion_boards':result_boards,
            'fit_marker_initial_positions':initial_positions,
            'focus_mesh':{'resource_sha256':DEFAULT_RESOURCES,'object':10207,'name':'Sphere',
                          'unscaled_half_extents':extents,'base_diameter':diameter},
            'ipd_handle':{'component':179, 'script':164, 'unweighted_time_value_tangent':keys,
                          'pre_post_infinity':[2,2]},
            'limitations':['Unity clone semantics and runtime XR pose/coordinate origin are not established',
                           'No Unity application or headset was executed'],
            'hardware_verified':False}
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('scene',type=Path);p.add_argument('global_assets',type=Path);p.add_argument('shared_assets',type=Path);p.add_argument('--output',type=Path,required=True)
    a=p.parse_args();result=verify(a.scene,a.global_assets,a.shared_assets);a.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
