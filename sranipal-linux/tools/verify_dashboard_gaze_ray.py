#!/usr/bin/env python3
"""Replay the dashboard's managed SDK-v2 ray and pose methods with supplied frames.

The .NET 10 SDK runs the original pure managed methods. No dashboard process,
native tracking DLL, live EyeData fetch, or Unity/OpenVR device call is needed.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile

import pefile


ASSEMBLIES = {
    'Assembly-CSharp.dll': '4810891b46ee12e6d73240f7b6dedbd5182a8af0a93e67ae4d160b0d90540d33',
    'Assembly-CSharp-firstpass.dll': '0f1ed91dfc4c5cf16a047df0a1a4692ce6e13d3a69c1485645cf62e842ea121c',
    'UnityEngine.dll': '81c647e0d69d8e9a19a9c0b21ff39ab8e9da5c41e8ac349e587c8fa83c4d4129',
    'UnityEngine.CoreModule.dll': 'dc702f119aa39a8b96d2780a2754616c6c28b862a89c81ba2e8ffc4af365ffee',
}
REA_EVIDENCE = [
    'ev_70a5cc42bef8aa698281b34e23b6bd6d999c883992dae2c939cfc3e6d89e49f5',
    'ev_a9106317a7dc4d8d8fbf9296ec06c3708775d63259d0b5c834dc641fa4f659c1',
    'ev_4a7b416aea274337adff153eb0332bf310577965faf40af909d0028e4eaf762c',
    'ev_5be65e3af7bf6e65f4f957dad9b10b9675e257b8c59af795561cf8379b1b7106',
]

# This small harness only loads the four pinned local assemblies. Checking the
# live-frame wrapper itself through IL avoids calling the original hardware SDK.
HARNESS = r"""
using System.Reflection;
using System.Runtime.Loader;
using System.Text.Json;

var root = args[0];
var context = AssemblyLoadContext.Default;
context.Resolving += (alc, name) => {
    string file = Path.Combine(root, name.Name + ".dll");
    return File.Exists(file) ? alc.LoadFromAssemblyPath(file) : null;
};
var app = context.LoadFromAssemblyPath(Path.Combine(root, "Assembly-CSharp.dll")).ManifestModule;
var getRay = (MethodInfo)app.ResolveMethod(0x060000d9)!;
var parameters = getRay.GetParameters();
var framework = app.Assembly.GetType("ViveSR.anipal.Eye.SRanipal_Eye_Framework", true)!;
var status = framework.GetField("<Status>k__BackingField", BindingFlags.NonPublic | BindingFlags.Static)!;
status.SetValue(null, Enum.ToObject(status.FieldType, 2));
var eyeNames = new[] {"left", "right", "combined"};

float[] Components(object v, params string[] axes) =>
    axes.Select(axis => (float)v.GetType().GetField(axis)!.GetValue(v)!).ToArray();

object Sample(int selected, ulong mask, float[] direction) {
    object frame = Activator.CreateInstance(parameters[2].ParameterType)!;
    var verboseField = frame.GetType().GetField("verbose_data")!;
    var verbose = verboseField.GetValue(frame)!;
    for (int i = 0; i < eyeNames.Length; ++i) {
        var field = verbose.GetType().GetField(eyeNames[i])!;
        var outer = field.GetValue(verbose)!;
        var nested = outer.GetType().GetField("eye_data");
        var single = nested?.GetValue(outer) ?? outer;
        single.GetType().GetField("eye_data_validata_bit_mask")!.SetValue(single, mask);
        var origin = single.GetType().GetField("gaze_origin_mm")!;
        var gaze = single.GetType().GetField("gaze_direction_normalized")!;
        origin.SetValue(single, Activator.CreateInstance(origin.FieldType, 123f + i, -42f - i, 512f + i));
        gaze.SetValue(single, Activator.CreateInstance(gaze.FieldType, direction[0], direction[1], direction[2]));
        if (nested != null) nested.SetValue(outer, single);
        field.SetValue(verbose, nested == null ? single : outer);
    }
    verboseField.SetValue(frame, verbose);
    object?[] callArgs = {Enum.ToObject(parameters[0].ParameterType, selected), null, frame};
    bool valid = (bool)getRay.Invoke(null, callArgs)!;
    var ray = callArgs[1]!;
    var originProperty = ray.GetType().GetProperty("origin")!;
    var directionProperty = ray.GetType().GetProperty("direction")!;
    float[] Read(PropertyInfo property) => Components(property.GetValue(ray)!, "x", "y", "z");
    var localOrigin = Read(originProperty);
    var localDirection = Read(directionProperty);
    // Dashboard assigns the world direction back to the ray. Supply a
    // vector directly here to test the setter independently of Transform.
    var vectorType = directionProperty.PropertyType;
    directionProperty.SetValue(ray, Activator.CreateInstance(vectorType, direction[0], direction[1], direction[2]));
    return new {valid, unity_origin_m = localOrigin, unity_direction = localDirection,
                independent_direction_setter = Read(directionProperty)};
}

var rigidCtor = (ConstructorInfo)app.ResolveMethod(0x06000221)!;
object Pose(float[] elements) {
    var matrix = Activator.CreateInstance(rigidCtor.GetParameters()[0].ParameterType)!;
    for (int i = 0; i < 12; i++) matrix.GetType().GetField("m" + i)!.SetValue(matrix, elements[i]);
    var rigid = rigidCtor.Invoke(new object[]{matrix});
    var pos = rigid.GetType().GetField("pos")!.GetValue(rigid)!;
    var rot = rigid.GetType().GetField("rot")!.GetValue(rigid)!;
    var rotate = rot.GetType().GetMethod("op_Multiply", new[]{rot.GetType(), pos.GetType()})!;
    var offset = pos.GetType().GetMethod("op_Addition", new[]{pos.GetType(), pos.GetType()})!;
    float[] Apply(float x, float y, float z, bool translate) {
        object local = Activator.CreateInstance(pos.GetType(), x, y, -z)!;
        var world = rotate.Invoke(null, new[]{rot, local})!;
        if (translate) world = offset.Invoke(null, new[]{world, pos})!;
        var result = Components(world, "x", "y", "z");
        result[2] = -result[2];
        return result;
    }
    return new {openvr_rows = elements, unity_position = Components(pos, "x","y","z"),
                unity_quaternion_xyzw = Components(rot, "x","y","z","w"),
                local_openvr_origin = new[]{.25f,-.5f,.125f}, local_openvr_dir = new[]{.6f,0f,-.8f},
                managed_unit_scale_world_origin = Apply(.25f,-.5f,.125f,true),
                managed_unit_scale_world_dir = Apply(.6f,0f,-.8f,false)};
}

var d = new float[]{3,-4,0};
var rays = new Dictionary<string,object>();
for (int i = 0; i < eyeNames.Length; i++) rays[eyeNames[i]] = Sample(i, 2, d);
rays["origin_only"] = Sample(2, 1, d);
rays["both_bits"] = Sample(2, 3, d);
rays["zero"] = Sample(2, 2, new float[]{0,0,0});
rays["epsilon_below"] = Sample(2, 2, new float[]{MathF.BitDecrement(1e-5f),0,0});
rays["epsilon"] = Sample(2, 2, new float[]{1e-5f,0,0});
rays["epsilon_above"] = Sample(2, 2, new float[]{MathF.BitIncrement(1e-5f),0,0});
rays["nan_component"] = Sample(2, 2, new float[]{float.NaN,0,1});
var poses = new {
    identity = Pose(new float[]{1,0,0,0, 0,1,0,0, 0,0,1,0}),
    // Rotation from unit quaternion (1,2,-3,4)/sqrt(30).
    oblique = Pose(new float[]{2f/15,14f/15,1f/3,-2, -2f/3,1f/3,-2f/3,1, -11f/15,-2f/15,2f/3,.25f}),
    quarter_turn_y = Pose(new float[]{0,0,1,1, 0,1,0,2, -1,0,0,3}),
    mixed_axis_half_turn = Pose(new float[]{0,-1,0,0, -1,0,0,0, 0,0,-1,0})
};
Console.WriteLine(JsonSerializer.Serialize(new {rays, poses}));
"""


def check_sites(pe, rva, sites):
    """Match labeled IL instruction sites in the SHA-pinned CLI module."""
    header = pe.get_data(rva, 12)
    if header[0] & 3 == 2:
        header_bytes, size = 1, header[0] >> 2
    else:
        assert header[0] & 3 == 3
        header_bytes = (struct.unpack_from('<H', header)[0] >> 12) * 4
        size = struct.unpack_from('<I', header, 4)[0]
    body = pe.get_data(rva + header_bytes, size)
    for offset, expected in sites.items():
        assert body[offset:offset + len(expected)] == expected, f'RVA {rva:#x}, IL {offset:#x}'


def token(opcode, value):
    return struct.pack('<BI', opcode, value)


def verify(root):
    managed = root / 'EyeCalibrationDashboard_Data' / 'Managed'
    with tempfile.TemporaryDirectory(prefix='dashboard-ray-') as tmp:
        stage = Path(tmp)
        pinned = stage / 'assemblies'
        pinned.mkdir()
        for filename, expected in ASSEMBLIES.items():
            raw = (managed / filename).read_bytes()
            if hashlib.sha256(raw).hexdigest() != expected:
                raise ValueError(f'Unexpected build of {filename}')
            (pinned / filename).write_bytes(raw)
        with pefile.PE(str(pinned / 'Assembly-CSharp.dll'), fast_load=True) as pe:
            check_sites(pe, 8272, {6: token(0x73, 0x0a000011), 18: token(0x7d, 0x04000004)})
            check_sites(pe, 8312, {
                0: token(0x28, 0x0600012b) + b'\x18\x2e', 89: b'\x16',
                94: token(0x6f, 0x0a000016) + b'\x2c', 115: token(0x7b, 0x0a000017),
                120: token(0x28, 0x06000221), 143: token(0x6f, 0x0a000019),
                166: token(0x6f, 0x0a00001a) + b'\x18', 174: token(0x28, 0x060000da) + b'\x39',
                204: token(0x6f, 0x0a00001c), 209: token(0x28, 0x0a00001d),
                234: token(0x6f, 0x0a00001f), 239: token(0x28, 0x0a000020),
                314: token(0x7b, 0x0a000026) + b'\x65' + token(0x7d, 0x0a000027),
                387: token(0x7b, 0x0a000026) + b'\x65' + token(0x7d, 0x0a000027),
                401: token(0x6f, 0x0a000029), 435: token(0x6f, 0x0a00002b),
            })
            check_sites(pe, 26737, {0: token(0x28, 0x060000ce) + b'\x26',
                                     8: token(0x7e, 0x040000d9), 13: token(0x28, 0x060000d9)})
            check_sites(pe, 24611, {0: token(0x28, 0x0a00010f), 36: token(0x28, 0x060000c0)})
        with pefile.PE(str(pinned / 'UnityEngine.CoreModule.dll'), fast_load=True) as pe:
            check_sites(pe, 215556, {5: token(0x28, 0x06001e7d)})  # TransformDirection_Injected
            check_sites(pe, 215796, {5: token(0x28, 0x06001e81)})  # TransformPoint_Injected
        (stage / 'probe.csproj').write_text(
            '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType>'
            '<DisableTransitiveFrameworkReferenceDownloads>true</DisableTransitiveFrameworkReferenceDownloads>'
            '<TargetFramework>net10.0</TargetFramework><ImplicitUsings>enable</ImplicitUsings>'
            '<Nullable>enable</Nullable></PropertyGroup></Project>')
        (stage / 'NuGet.Config').write_text(
            '<configuration><packageSources><clear /></packageSources></configuration>')
        (stage / 'Program.cs').write_text(HARNESS)
        env = dict(os.environ, DOTNET_NOLOGO='1', DOTNET_CLI_TELEMETRY_OPTOUT='1',
                   DOTNET_CLI_HOME=str(stage), DOTNET_SKIP_FIRST_TIME_EXPERIENCE='1')
        subprocess.run(['dotnet', 'build', 'probe.csproj', '--nologo', '--verbosity', 'quiet'],
                       cwd=stage, env=env, check=True)
        result = subprocess.check_output(['dotnet', stage / 'bin/Debug/net10.0/probe.dll', pinned],
                                         cwd=stage, env=env, text=True)
    replay = json.loads(result)
    rays = replay['rays']
    for i, name in enumerate(('left', 'right', 'combined')):
        sample = rays[name]
        assert sample['valid'] and sample['unity_direction'] == [-.6, -.8, 0]
        assert all(abs(actual - expected) < 1.e-7 for actual, expected in zip(
            sample['unity_origin_m'], [(123+i)/1000, (-42-i)/1000, (512+i)/1000], strict=True))
    assert rays['both_bits'] == rays['combined'] and not rays['origin_only']['valid']
    for name in ('zero', 'epsilon_below', 'epsilon', 'nan_component'):
        assert rays[name]['valid'] and rays[name]['unity_direction'] == [0, 0, 0]
        assert rays[name]['independent_direction_setter'] == [0, 0, 0]
    assert rays['epsilon_above']['unity_direction'] == [-1, 0, 0]
    assert rays['epsilon_above']['independent_direction_setter'] == [1, 0, 0]
    assert replay['poses']['quarter_turn_y']['unity_position'] == [1, 2, -3]
    half_turn = replay['poses']['mixed_axis_half_turn']['unity_quaternion_xyzw']
    assert half_turn[0] == half_turn[1] and half_turn[0] > 0.7071 and half_turn[2:] == [0, 0]
    return {
        'assembly_sha256': ASSEMBLIES, 'rea_evidence': REA_EVIDENCE,
        'dashboard_gaze_source': 'combined (2)', 'required_validity_mask': 2,
        'sdk_to_unity_local': {'origin_m': '0.001f * (x, y, z)',
                               'direction': 'Ray normalizes (-x, y, z)'},
        'unity_to_openvr_world': {'source': '(x, y, -z)', 'direction': '(x, y, -z)'},
        'openvr_head_local': {'origin_m': '0.001f * (x, y, -z)',
                              'direction': 'normalize(-x, y, -z)'},
        'pose_source': 'First pose of GetLastPoseForTrackedDeviceIndex(0), mDeviceToAbsoluteTracking.',
        'hmd_matrix_to_unity': 'S M S, where S reflects Z and homogeneous W stays 1. '
                               'Extract position from column 3 and rotation via the dashboard quaternion helper.',
        'world_ray': 'TransformPoint(origin), TransformDirection(direction) on HMD_Object. '
                     'Assigning Ray.direction normalizes a second time. '
                     'Convert world Z, use compositor.GetTrackingSpace(), then ComputeOverlayIntersection.',
        'frame_fetch': 'UpdateData can fetch once per Unity frame. Its caller discards the Boolean '
                       'status and uses EyeData_. The dashboard first requires framework status WORKING (2).',
        'normalization': 'Float32 magnitude > float32(1e-5) selects component-wise division. '
                         'A zero, at-threshold, or unordered magnitude selects the zero vector.',
        'original_managed_replay': replay,
        'limits': ['Explicit synthetic frames, framework status and OpenVR poses supplied by verifier.',
                   'Managed pose fixtures use unit scale and Quaternion * Vector3, followed by position addition for points. '
                   'Unity native TransformPoint/TransformDirection and compositor intersection were not invoked.',
                   'Managed constructor replay exercises unsigned quaternion magnitudes and sign recovery. '
                   'Exact mixed-axis half-turns may lose rotation signs when antisymmetric differences vanish.',
                   'Cross-runtime floating-point bit equivalence, optical gaze accuracy, eye-to-headset calibration, '
                   'and physical overlay alignment are unmeasured.'],
        'hardware_accessed': False,
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path, help='extracted eye_calibration_dashboard directory')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.write_text(json.dumps(verify(args.root), indent=2) + '\n')
