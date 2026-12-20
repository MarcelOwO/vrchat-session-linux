#!/usr/bin/env python3
"""Build an uninstalled Linux SRanipal module bridge from a verified checkout."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile

ROOT=Path(__file__).resolve().parents[1]
BASE_COMMIT='deecdfa3932c32899920415b837f10211c13b2ec'
ASSEMBLIES=('VRCFaceTracking.SDK','VRCFaceTracking.Core','Microsoft.Extensions.Logging.Abstractions')

def run(*args,cwd=None,env=None,capture=False):
    return subprocess.run(args,cwd=cwd,env=env,check=True,text=True,
                          stdout=subprocess.PIPE if capture else None).stdout

def digest(path):
    h=hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):h.update(chunk)
    return h.hexdigest()

def configure_project(path,app):
    tree=ET.parse(path);root=tree.getroot();removed=0
    for group in root.findall('ItemGroup'):
        for item in list(group):
            if item.tag=='PackageReference' and item.get('Include')=='Microsoft.Extensions.Logging.Abstractions':
                group.remove(item);removed+=1
    if removed!=1:raise ValueError('Unexpected upstream logging dependency')
    properties = ET.SubElement(root, 'PropertyGroup')
    ET.SubElement(properties, 'Deterministic').text = 'true'
    ET.SubElement(properties, 'PathMap').text = '$(MSBuildProjectDirectory)=/_/SRanipalExtTrackingModule'
    # The temporary staging directory may be inside a different Git checkout.
    # Source identity is recorded explicitly in bridge-build.json.
    ET.SubElement(properties, 'EnableSourceControlManagerQueries').text = 'false'
    ET.SubElement(properties, 'EnableSourceLink').text = 'false'
    references={item.get('Include'):item for item in root.findall('./ItemGroup/Reference')}
    group=ET.SubElement(root,'ItemGroup')
    for name in ASSEMBLIES:
        item=references.get(name)
        if item is None:item=ET.SubElement(group,'Reference',Include=name)
        hint=item.find('HintPath')
        if hint is None:hint=ET.SubElement(item,'HintPath')
        hint.text=str(app/(name+'.dll'))
    tree.write(path,encoding='utf-8',xml_declaration=True)

def build(upstream,app,output):
    upstream=Path(upstream).resolve(strict=True);app=Path(app).resolve(strict=True)
    output=Path(output).absolute()
    if output.exists() or output.is_symlink():raise FileExistsError('Output already exists')
    if not output.parent.is_dir():raise ValueError('Output parent directory does not exist')
    head=run('git','-C',str(upstream),'rev-parse','HEAD',capture=True).strip()
    if head!=BASE_COMMIT:raise ValueError('Unsupported upstream module commit')
    dirty=run('git','-C',str(upstream),'status','--porcelain','--untracked-files=no','--','SRanipalExtTrackingModule',capture=True)
    if dirty:raise ValueError('Upstream module has tracked local changes')
    for name in ASSEMBLIES:
        if not (app/(name+'.dll')).is_file():raise FileNotFoundError(f'Missing application assembly: {name}.dll')
    patch=ROOT/'patches/sranipal-module-linux.patch'
    source=upstream/'SRanipalExtTrackingModule'
    if not source.is_dir():raise FileNotFoundError('Upstream module source not found')
    with tempfile.TemporaryDirectory(prefix='.vrc-bridge-',dir=output.parent) as temp:
        tmp=Path(temp);projectroot=tmp/'source';projectroot.mkdir()
        tracked=run('git','-C',str(upstream),'ls-files','-z','--','SRanipalExtTrackingModule',capture=True)
        for name in tracked.split('\0'):
            if not name or Path(name).suffix.lower() not in ('.cs','.csproj','.png'):continue
            item=upstream/name
            if item.is_symlink() or not item.is_file() or not item.resolve().is_relative_to(source):
                raise ValueError('Invalid upstream source path')
            target=projectroot/name;target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(item,target)
        # A build under this checkout must not cause git apply to filter out
        # every upstream file as outside its current working directory.
        patch_env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(tmp.resolve()))
        run('git','apply','--check',str(patch),cwd=projectroot,env=patch_env)
        run('git','apply',str(patch),cwd=projectroot,env=patch_env)
        interface = projectroot/'SRanipalExtTrackingModule/SRanipalTrackingInterface.cs'
        if 'SRANIPAL_LINUX_WAIT_FOR_PRODUCER' not in interface.read_text():
            raise RuntimeError('Linux module patch was not applied')
        project=projectroot/'SRanipalExtTrackingModule/SRanipalExtTrackingModule.csproj'
        configure_project(project,app)
        config=tmp/'NuGet.Config';config.write_text('<configuration><packageSources><clear /></packageSources></configuration>\n')
        env=os.environ.copy();env['DOTNET_CLI_HOME']=str(tmp/'dotnet-home')
        env.setdefault('NUGET_PACKAGES',str(Path.home()/'.nuget/packages'))
        env['DOTNET_SKIP_FIRST_TIME_EXPERIENCE']='1';env['DOTNET_CLI_TELEMETRY_OPTOUT']='1';env['DOTNET_NOLOGO']='1'
        run('dotnet','restore',str(project),'--configfile',str(config),env=env)
        managed=tmp/'managed'
        run('dotnet','build',str(project),'--no-restore','-c','Release','-o',str(managed),env=env)
        native=tmp/'native'
        run('cmake','-S',str(ROOT),'-B',str(native),'-DCMAKE_BUILD_TYPE=Release')
        run('cmake','--build',str(native),'--parallel','2')
        files={'SRanipalExtTrackingModule.dll':managed/'SRanipalExtTrackingModule.dll',
               'libSRanipal.so':native/'libSRanipal.so'}
        if not all(path.is_file() for path in files.values()):raise RuntimeError('Bridge build did not produce expected files')
        metadata={'schema':1,'upstream_commit':head,'patch_sha256':digest(patch),
                  'application_assemblies':{name+'.dll':digest(app/(name+'.dll')) for name in ASSEMBLIES},
                  'files':{name:digest(path) for name,path in files.items()},
                  'hardware_verified':False,'application_lifecycle_verified':False}
        output.mkdir()
        try:
            for name,path in files.items():shutil.copy2(path,output/name)
            (output/'bridge-build.json').write_text(json.dumps(metadata,indent=2)+'\n')
            with zipfile.ZipFile(output/'SRanipal-Linux.zip','x') as archive:
                for path in (ROOT/'patches'/'module.json', *files.values()):
                    entry = zipfile.ZipInfo(path.name)  # Stable ZIP epoch, independent of file mtimes.
                    entry.create_system = 3  # POSIX
                    entry.external_attr = (0o100755 if path.suffix == '.so' else 0o100644) << 16
                    archive.writestr(entry, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED)
        except BaseException:
            shutil.rmtree(output);raise
    return output

def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--upstream',required=True,help='Clean SRanipalTrackingModule git checkout at the supported commit')
    parser.add_argument('--vrcft-dir',required=True,help='Installed native Linux VRCFaceTracking application directory')
    parser.add_argument('--output',required=True,help='New output directory; never overwritten')
    args=parser.parse_args(argv)
    try:result=build(args.upstream,args.vrcft_dir,args.output)
    except (OSError,ValueError,subprocess.CalledProcessError) as error:
        print(f'Bridge build failed: {error}',file=sys.stderr);return 1
    print(f'Built uninstalled bridge at {result}; hardware and full application are not verified')
    return 0

if __name__=='__main__':raise SystemExit(main())
