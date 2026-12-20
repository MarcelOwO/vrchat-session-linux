#!/usr/bin/env python3
"""Check the SteamVR manifest, dashboard scene and relevant managed instruction sites."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import struct

import pefile

from verify_calibration_scene import read_objects
from sranipal_linux.calibration_dashboard import (
    DOT_HOVER, DOT_NORMAL, EVALUATION_DOTS, HEIGHT, KEY, OVERLAY_WIDTH_METERS,
    PIXELS_PER_CANVAS_UNIT, TARGET_HIT_HALF, TITLE, WIDTH,
)

ASSEMBLY = '4810891b46ee12e6d73240f7b6dedbd5182a8af0a93e67ae4d160b0d90540d33'
SCENE = '66cae5fe175fb242a04026a632a496cbe253f5093f0bec17ab027c95d6c3033d'

SHARED = '4754d7c691bd71cef45519e098b19e5262d8905704389c340b2407a61986c703'
MANAGERS = '1fe1e45f9efb17df92882365204e83e928b520e81907f7512d3126226cfd6e4e'
UI = '94e830bb9d8a8b4a7a1ae15b5f8a5ebbae83294c112909f20bf31dec62db6093'


def verify_projection(assets, objects, transforms, by_name):
    _, _, shared = read_objects(assets/'sharedassets0.assets', SHARED)
    camera = objects[135][1]
    assert objects[135][0] == 20 and struct.unpack_from('<q', camera, 4)[0] == by_name['Dashboard_Camera']
    # Full viewport, orthographic projection and Dashboard_RT as render target.
    assert struct.unpack_from('<4f', camera, 0x40) == (0,0,1,1)
    assert camera[0x5c] == 1
    half_height, = struct.unpack_from('<f', camera, 0x60)
    assert struct.unpack_from('<iq', camera, 0x70) == (2,324)
    assert shared[324][0] == 84
    texture_size = struct.unpack_from('<2I', shared[324][1], 24)
    assert texture_size == (1600,1080) and WIDTH * texture_size[1] == HEIGHT * texture_size[0]

    camera_transform = objects[124][1]
    canvas_transform = objects[transforms[by_name['Dashboard_Canvas']][0]][1]
    assert struct.unpack_from('<q', camera_transform, 4)[0] == by_name['Dashboard_Camera']
    assert camera_transform[12:28] == canvas_transform[12:28]  # same rotation
    assert struct.unpack_from('<3f', camera_transform, 28) == (0,0,0)
    assert struct.unpack_from('<3f', canvas_transform, 28)[::2] == (0,0)
    assert math.isclose(struct.unpack_from('<f', canvas_transform, 32)[0], -.13, abs_tol=1e-6)
    sx, sy = struct.unpack_from('<2f', canvas_transform, 40)
    assert math.isclose(sx,.01,abs_tol=1e-7) and sx == sy and half_height == .5
    assert math.isclose(HEIGHT * sy / (2 * half_height), PIXELS_PER_CANVAS_UNIT, rel_tol=1e-6)
    assert struct.unpack_from('<Iiq', objects[221][1], 16) == (2,0,135)  # WorldSpace canvas uses this camera
    for name in ('Dots', 'Evaluation_Page'):
        data = objects[transforms[by_name[name]][0]][1]
        assert struct.unpack_from('<10f', data, 12) == (0.,0.,0.,1., 0.,0.,0., 1.,1.,1.)
    assert struct.unpack_from('<f', objects[353][1], 140)[0] == OVERLAY_WIDTH_METERS == 2.5

    # The UI Image uses the dot sprite rect, whose RGBA texture includes transparent margins.
    sprite = shared[546][1]
    assert sprite[4:13] == b'eyeui_dot' and struct.unpack_from('<iq', sprite, 116) == (0,225)
    texture = shared[225][1]
    width, height = struct.unpack_from('<2I', texture, 24)
    assert (width, height) == (119,118) and struct.unpack_from('<I', texture, 36)[0] == 4  # RGBA32
    start, length, name_length = struct.unpack_from('<3I', texture, 96)
    assert texture[108:108+name_length] == b'sharedassets0.assets.resS' and length == width*height*4
    with (assets/'sharedassets0.assets.resS').open('rb') as raw:
        raw.seek(start)
        alpha = raw.read(length)[3::4]
    xs = [i % width for i, value in enumerate(alpha) if value]
    ys = [i // width for i, value in enumerate(alpha) if value]
    assert (min(xs), max(xs), min(ys), max(ys)) == (32,86,32,85)
    close_transform, close_parent, close = transforms[by_name['Close_Button']]
    assert close_parent == transforms[by_name['Evaluation_Page']][0]
    assert all(math.isclose(a,b,abs_tol=1e-5) for a,b in zip(close[4:8], (0,-10.7,110,34)))
    assert all(math.isclose(v,.15,abs_tol=1e-6) for v in struct.unpack_from('<2f',objects[close_transform][1],40))
    return {'render_texture': texture_size, 'orthographic_half_height_m': half_height,
            'canvas_m_per_unit': round(sy,2), 'view_height_canvas_units': 100,
            'overlay_width_m': OVERLAY_WIDTH_METERS, 'dot_texture_size': [width,height],
            'dot_nontransparent_extent_px': [55,54], 'normal_rgba': DOT_NORMAL, 'hover_rgba': DOT_HOVER}


def verify(root):
    manifest = json.loads((root/'dashboard.vrmanifest').read_text())
    app, = manifest['applications']
    assert (app['app_key'], app['binary_path_windows'], app['is_dashboard_overlay'], app['arguments'],
            app['strings']['en_us']['name']) == (KEY.decode(), 'EyeCalibrationDashboard.exe', True,
                                                '-batchmode', TITLE.decode())
    assets = root/'EyeCalibrationDashboard_Data'
    raw = (assets/'Managed/Assembly-CSharp.dll').read_bytes()
    assert hashlib.sha256(raw).hexdigest() == ASSEMBLY
    pe = pefile.PE(data=raw)

    def check(rva, size, calls, assembly=pe):
        header = assembly.get_data(rva, 12)
        assert struct.unpack_from('<I',header,4)[0] == size
        code = assembly.get_data(rva + 12, size)
        for offset, opcode, token in calls:
            assert code[offset:offset+5] == struct.pack('<BI', opcode, token)
        return code

    gaze = check(8312,473, [(94,0x6f,0x0a000016), (174,0x28,0x060000da), (435,0x6f,0x0a00002b)])
    assert gaze[171] == 0x18 and gaze[319] == gaze[392] == 0x65  # combined; negate world Z
    eye = check(26312,300, [(138,0x28,0x060000e6), (168,0x28,0x0a000105)])
    assert eye[137] == 0x17 and eye[163:168] == struct.pack('<Bf',0x22,.001)
    assert eye[204:209] == struct.pack('<Bf',0x22,-1.)  # Unity ray direction X
    check(16260,553,[(113,0x6f,0x0a0000a3)])
    check(9864,90,[(8,0x72,0x7000028d),(59,0x28,0x0600002a),(84,0x28,0x0600002a)])
    # State_Finish selects the dashboard callback from IsCalibrationSuccess.
    finish = check(42620, 214, [(41,0x28,0x06000188), (70,0x6f,0x06000011),
                                (129,0x6f,0x06000014), (207,0x6f,0x06000016)])
    assert finish[46:48] == b'\x2c\x58'  # false branches to IL 136 (failure board)
    check(39444, 107, [(42,0x28,0x0600001e), (94,0x28,0x06000020), (100,0x28,0x06000025)])
    check(39596, 117, [(42,0x28,0x0600001d), (98,0x6f,0x06000133), (104,0x28,0x06000020)])


    # UpdateSimulatedMouse: width*u, height*(1-v); raycast; GetComponentInParent<Selectable>;
    # CompareTag; dispatch IPointerEnterHandler / IPointerExitHandler to differences of target sets.
    mouse = check(8800, 483, [(0x64,0x6f,0x0a000031), (0x7d,0x6f,0x0a000030),
                              (0xbc,0x6f,0x0a000039), (0x10f,0x6f,0x2b000001),
                              (0x128,0x6f,0x0a000043), (0x177,0x28,0x2b000002), (0x1c3,0x28,0x2b000003)])
    assert mouse[0x69:0x6c] == bytes.fromhex('6b 03 5a')
    assert mouse[0x82:0x8b] == bytes.fromhex('6b 22 00 00 80 3f 04 59 5a')
    assert gaze[0x1b8:0x1ba] == bytes.fromhex('2c 1e') and gaze[0x1d8] == 0x2a  # miss returns
    ui_raw = (assets/'Managed/UnityEngine.UI.dll').read_bytes()
    assert hashlib.sha256(ui_raw).hexdigest() == UI
    ui = pefile.PE(data=ui_raw)
    check(52468,284,[(0x25,0x6f,0x06000240), (0x4c,0x28,0x0a0001bf), (0x93,0x6f,0x06000267)],ui)
    image_ctor = check(54508,97,[(0x34,0x7d,0x04000140)],ui)
    assert image_ctor[0x2f:0x34] == struct.pack('<Bf',0x22,0.)
    image_hit = check(66448,367,[(2,0x28,0x060002a1)],ui)
    assert image_hit[7:0x12] == bytes.fromhex('22 00 00 00 00 42 07 00 00 00 17')

    _,_,objects = read_objects(assets/'level0',SCENE)
    kind, button = objects[348]
    assert kind == 114
    handlers = [('ShowBackground',60), ('DisableDashboardInput',268), ('ShowCalibration',496)]
    for name, offset in handlers:
        assert button[offset:offset+len(name)] == name.encode('ascii')
    by_name,transforms = {},{}
    for path,(kind,data) in objects.items():
        if kind == 1:
            count, = struct.unpack_from('<I',data)
            offset = 4 + 12*count + 4
            length, = struct.unpack_from('<I',data,offset)
            by_name[data[offset+4:offset+4+length].decode()] = path
        elif kind == 224:
            owner, = struct.unpack_from('<q',data,4)
            children, = struct.unpack_from('<I',data,52)
            parent, = struct.unpack_from('<q', data, 60+12*children)
            transforms[owner] = (path, parent, struct.unpack('<10f', data[-40:]))
    projection = verify_projection(assets, objects, transforms, by_name)
    _, _, managers = read_objects(assets/'globalgamemanagers', MANAGERS)
    tag_kind, tag_manager = managers[3]
    assert tag_kind == 78 and tag_manager.startswith(
        struct.pack('<II12sI8s', 2,9,b'PointerUI',5,b'EyeUI'))
    assert struct.unpack_from('<iqiqiq', objects[409][1], 32) == (0,353,0,396,2,324)
    def components(owner):
        data = objects[owner][1]
        return [struct.unpack_from('<q', data, 8+12*i)[0] for i in range(struct.unpack_from('<I', data)[0])]

    def script(owner, script_id):
        match, = [objects[i][1] for i in components(owner) if objects[i][0] == 114 and
                  struct.unpack_from('<iq', objects[i][1], 16) == (1,script_id)]
        return match

    centers = []
    for i in range(9):
        owner = by_name['Dot' if i==0 else f'Dot ({i})']
        path,parent,rect = transforms[owner]
        assert objects[owner][1][-3:] == struct.pack('<HB',20001,1)
        assert all(math.isclose(v,.8,abs_tol=1e-6) for v in struct.unpack_from('<3f',objects[path][1],40))
        image = script(owner,33)
        assert image[60] == 1 and struct.unpack_from('<iq',image,196) == (2,546)
        button = script(owner,260)
        assert tuple(round(v*255) for v in struct.unpack_from('<4f',button,88)) == DOT_NORMAL
        assert tuple(round(v*255) for v in struct.unpack_from('<4f',button,104)) == DOT_HOVER
        child, = [child for child, (_, par, _) in transforms.items() if par == path]
        child_path, _, child_rect = transforms[child]
        assert child_rect == (.5,.5,.5,.5,0,0,18,18,.5,.5)
        assert struct.unpack_from('<3f', objects[child_path][1], 40) == (1.,1.,1.)
        assert objects[child][1][-1] == 1
        child_image = script(child,33)
        assert struct.unpack_from('<f', child_image, 56)[0] == 0 and child_image[60] == 1
        renderer, = [objects[c][1] for c in components(child) if objects[c][0] == 222]
        assert renderer[12] == 0  # m_CullTransparentMesh
        assert math.isclose(TARGET_HIT_HALF, child_rect[6]*.8/2*PIXELS_PER_CANVAS_UNIT)
        assert parent == transforms[by_name['Dots']][0]
        assert rect[:4] == (.5,.5,.5,.5) and rect[-4:] == (10,10,.5,.5)
        centers.append(tuple(round(v,1) for v in rect[4:6]))
    assert tuple(centers) == EVALUATION_DOTS
    assert transforms[by_name['Dashboard_Canvas']][2][6:8] == (160,108)
    return {'assembly_sha256': ASSEMBLY, 'scene_sha256': SCENE, 'openvr_app_key': app['app_key'],
            'evaluation_centers': centers, 'canvas_size':[160,108], 'eye_sdk_version':2,
            'evaluation_geometry': {**projection, 'child_button_hit_rect_canvas_units': [14.4,14.4],
                'unity_screen_point': ['width*u','height*(1-v)'], 'linux_raster_point': ['width*u','height*v'],
                'hit_filter': 'RectTransform graphic raycast, GetComponentInParent<Selectable>, EyeUI tag',
                'no_overlay_intersection': 'leave current pointer targets unchanged',
                'blank_overlay_hit': 'send pointer exit', 'ui_assembly_sha256': UI, 'shared_assets_sha256': SHARED,
                'scope': 'Offline scene and IL verification. Live SteamVR orientation, sprite rasterization and tint transitions are unmeasured.'},
            'calibration_finish': {'selector': 'SRanipal_CalibrationProcesser.IsCalibrationSuccess',
                'success': ['WriteLastCalibratedTime', 'CalibrationSuccessHandler', 'ShowEvaluationPage'],
                'failure': ['CalibrationFailedHandler', 'ShowLandingPage', 'StopFramework'],
                'selector_and_callback_il': [41, 129, 207]},
            'gaze_source':'combined', 'calibration_timestamp_format':'yyyyMMddHHmmss',
            'history_written_on_success':True, 'dashboard_calibration_button_methods':[name for name,_ in handlers], 'dashboard_transitions_observed':['landing','calibration','evaluation'],
            'source_evidence':['ev_b7d1c4f31dfd0d38fe849e38860eaaec285adc26dbc7336c1781cb41bb66794a',
                               'ev_2e9b480cebfd6fc142807ae2c350234b3d4a34953a0afe6d6ec913fcd9605d25',
                               'ev_93e850c38eb767ccd577218cec22acf33c77f1340f91f2dfeb999d1673f966b9'],
            'hardware_accessed':False}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    args = parser.parse_args()
    args.output.write_text(json.dumps(verify(args.root),indent=2)+'\n')
