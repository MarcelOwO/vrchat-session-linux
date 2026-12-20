#!/usr/bin/env python3
"""Replay both Windows Steam-language switches and inspect their shipped Unity locale identifiers."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile

from verify_calibration_scene import read_objects


BUILDS = {
    'dashboard': ('eye_calibration_dashboard/EyeCalibrationDashboard_Data',
                  '4810891b46ee12e6d73240f7b6dedbd5182a8af0a93e67ae4d160b0d90540d33',
                  'd36a16ab37a7824d3d659632e7c3811bebaf87b71addcf9fba2d4019c665a009'),
    'agreement': ('eye_eula/EyeEULA_Data',
                  '0ea28a09e3dc0ccd59d6538c980f063b30d2fd659f2f63d022d5c22398ada03f',
                  '04f5df62d0dd4165cfcb4477d6b8f71c9220c9d512e5d1dc94185c4bd2d6f8ad'),
}
UNITY = {
    'UnityEngine.dll':'81c647e0d69d8e9a19a9c0b21ff39ab8e9da5c41e8ac349e587c8fa83c4d4129',
    'UnityEngine.CoreModule.dll':'dc702f119aa39a8b96d2780a2754616c6c28b862a89c81ba2e8ffc4af365ffee',
}
PROBE = r"""
using System.Reflection;
using System.Runtime.Loader;
using System.Text.Json;

var dir = args[0];
AssemblyLoadContext.Default.Resolving += (_, name) => {
    var path = Path.Combine(dir, name.Name + ".dll");
    return File.Exists(path) ? Assembly.LoadFrom(path) : null;
};
var module = Assembly.LoadFrom(Path.Combine(dir,"Assembly-CSharp.dll")).ManifestModule;
var type = module.GetType("Localization",true)!;
const BindingFlags methods = BindingFlags.Static|BindingFlags.Instance|BindingFlags.NonPublic|BindingFlags.Public;
MethodInfo Method(string name) => type.GetMethod(name,methods)!;
byte[] Body(string name) => Method(name).GetMethodBody()!.GetILAsByteArray()!;
int Token(byte[] il,int off,byte op) {
    if (il[off] != op) throw new InvalidDataException($"Unexpected opcode at IL_{off:x4}");
    return BitConverter.ToInt32(il,off+1);
}
string Literal(byte[] il,int offset) => module.ResolveString(Token(il,offset,0x72));
void Verify(bool ok) {if (!ok) throw new InvalidDataException("Unexpected reference IL");}

var awake = Body("Awake");
Verify(module.ResolveMethod(Token(awake,10,0x28))!.Name=="GetSteamClientLanguage");
Verify(module.ResolveMethod(Token(awake,15,0x28))!.Name=="GetCountryCode");
var source = Body("GetSteamClientLanguage");
Verify(module.ResolveField(Token(source,0,0x7e))!.Name=="CurrentUser");
Verify(Literal(source,5)==@"Software\Valve\Steam" && Literal(source,26)=="Language");
Verify(module.ResolveMethod(Token(source,10,0x6f))!.Name=="OpenSubKey");
Verify(module.ResolveMethod(Token(source,31,0x6f))!.Name=="GetValue");
foreach (int offset in new[]{19,40}) Verify(module.ResolveField(Token(source,offset,0x7e))!.Name=="Empty");
var load = Body("LoadLocalizationData");
Verify(Literal(load,0)=="Localization/" && Literal(load,31)=="Localization/en");
Verify(module.ResolveMethod(Token(load,51,0x28))!.Name=="LoadDefaultEnglishStrings");

var probe = Method("GetCountryCode");
var link = type.GetMethod("GetEULALink",methods);
var code = Body("GetCountryCode");
object Replay(string? token) {
    var result=probe.Invoke(null,new object?[]{token})!;
    string Field(string name) => (string)result.GetType().GetField(name,methods)!.GetValue(result)!;
    return new {resource=Field("localization"),culture=Field("culture"),
                url=link?.Invoke(null,new[]{result})};
}
// The 18 ordinal equality branches have identical widths in both pinned builds.
var routes = new SortedDictionary<string,object>(StringComparer.Ordinal);
for(int i=0;i<18;i++) {
    int offset=0x130+i*21;
    var token=Literal(code,offset);
    var equals=module.ResolveMethod(Token(code,offset+5,0x28))!;
    Verify(equals.DeclaringType==typeof(string) && equals.Name=="op_Equality");
    routes.Add(token,Replay(token));
}
var fallback=JsonSerializer.Serialize(Replay("english"));
foreach (var token in new string?[]{null,"","ENGLISH","german ","GERMAN","de","de-DE","portuguese"})
    Verify(JsonSerializer.Serialize(Replay(token))==fallback);
Console.WriteLine(JsonSerializer.Serialize(routes));
"""


def read_locale_assets(path, digest):
    locales = {}
    for kind, data in read_objects(path, digest)[2].values():
        if kind != 49:  # Unity TextAsset: aligned UTF-8 asset name, followed by text bytes.
            continue
        size, = struct.unpack_from('<I', data)
        name = data[4:4+size].decode()
        offset = (4+size+3) & ~3
        length, = struct.unpack_from('<I', data, offset)
        content = data[offset+4:offset+4+length].decode('utf-8-sig')
        if not content.lstrip().startswith('{'):
            continue  # Also contains Unity line-breaking tables.
        document = json.loads(content)
        if 'eye_eula_direction' in document:
            if name in locales:
                raise ValueError(f'Duplicate localization asset {name!r}')
            locales[name] = document
    return locales


def verify(root):
    with tempfile.TemporaryDirectory(prefix='sranipal-locales-') as tmp:
        stage = Path(tmp)
        (stage/'probe.csproj').write_text('<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup>'
            '<DisableTransitiveFrameworkReferenceDownloads>true</DisableTransitiveFrameworkReferenceDownloads><OutputType>Exe</OutputType><TargetFramework>net10.0</TargetFramework>'
            '<ImplicitUsings>enable</ImplicitUsings><Nullable>enable</Nullable>'
            '</PropertyGroup></Project>')
        (stage/'NuGet.Config').write_text('<configuration><packageSources><clear/></packageSources></configuration>')
        (stage/'Program.cs').write_text(PROBE)
        env = dict(os.environ, DOTNET_NOLOGO='1', DOTNET_CLI_TELEMETRY_OPTOUT='1',
                   DOTNET_CLI_HOME=tmp, DOTNET_SKIP_FIRST_TIME_EXPERIENCE='1')
        subprocess.run(['dotnet','build','-v','quiet','--configfile','NuGet.Config'],
                       cwd=stage,env=env,check=True,stdout=sys.stderr)
        routes, provenance = {}, {}
        for name, (subdir, assembly, assets) in BUILDS.items():
            source = root/'tools'/subdir
            pinned = stage/name
            pinned.mkdir()
            for file,digest in {'Assembly-CSharp.dll':assembly,**UNITY}.items():
                data = (source/'Managed'/file).read_bytes()
                if hashlib.sha256(data).hexdigest()!=digest:
                    raise ValueError(f'Unexpected build: {source/file}')
                (pinned/file).write_bytes(data)
            routes[name] = json.loads(subprocess.check_output(
                ['dotnet',stage/'bin/Debug/net10.0/probe.dll',pinned],cwd=stage,env=env))
            resources = set(read_locale_assets(source/'resources.assets',assets))
            if resources != {r['resource'] for r in routes[name].values()}:
                raise ValueError(f'{name} resource language set differs from code')
            provenance[name] = {'assembly_sha256':assembly,'resources_sha256':assets}
    if ({k:(v['resource'],v['culture']) for k,v in routes['dashboard'].items()} !=
            {k:(v['resource'],v['culture']) for k,v in routes['agreement'].items()}):
        raise ValueError('Windows language mappings differ')
    return {'source':'HKCU/Software/Valve/Steam/Language', 'selection':'case-sensitive Steam token',
            'resource_fallback':['selected locale','en','built-in English'], 'default_token':'english',
            'both_apps_share_all_languages':True, 'builds':provenance,
            'rea_managed_evidence':{
                'agreement':'ev_fc17bfc4971d3b6e9faf8ead5652eae5bca425ffb59232a9fff88b3febde1ca6',
                'dashboard':'ev_e134569c342589e5f7bd279c59472759c0f4dfca7ec0ffe6167b6480d919d95c'},
            'agreement_routes':routes['agreement']}


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root',type=Path,help='Extracted SourceDir/SRanipal directory')
    print(json.dumps(verify(parser.parse_args().root.resolve()),indent=2))
