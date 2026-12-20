# Build the VRCFaceTracking bridge

The Linux changes to the upstream [SRanipalTrackingModule](https://github.com/VRCFaceTracking/SRanipalTrackingModule) are in [sranipal-module-linux.patch](sranipal-module-linux.patch). The build tool applies the patch to a temporary copy of a pinned revision, compiles against your installed VRCFaceTracking assemblies and packages the managed module with this project's C SDK shim. It leaves the upstream checkout and VRCFaceTracking installation unchanged.

## Build and install

Use the .NET 10 SDK with its reference packs, CMake, a C compiler, Git and the native Linux build of VRCFaceTracking 6. Run from `sranipal-linux/` and set `VRCFT_DIR` to the directory containing `VRCFaceTracking.SDK.dll`, `VRCFaceTracking.Core.dll` and `Microsoft.Extensions.Logging.Abstractions.dll`.

```sh
export VRCFT_DIR="/path/to/VRCFaceTracking"
mkdir -p build
git clone https://github.com/VRCFaceTracking/SRanipalTrackingModule.git build/upstream
git -C build/upstream checkout --detach deecdfa3932c32899920415b837f10211c13b2ec
python3 tools/build_vrc_bridge.py \
  --upstream build/upstream --vrcft-dir "$VRCFT_DIR" --output build/vrcft-linux
```

The output must be a new directory. The tool disables online NuGet sources. It records binary and dependency hashes in `bridge-build.json`. To check the package against the installed module process using synthetic frames, run

```sh
.venv/bin/python tools/verify_python_vrcft_replay.py \
  --package build/vrcft-linux/SRanipal-Linux.zip --application "$VRCFT_DIR"
```

In VRCFaceTracking's module registry, choose **Install from .zip**, select `build/vrcft-linux/SRanipal-Linux.zip` and choose **SRanipal Linux** for the channels you want. Fully quit and reopen VRCFaceTracking after changing the module. Enable OSC in VRChat and use an avatar with matching parameters.

## Steam runtime access

The host publishes frames and SDK discovery records in the same private directory. If Steam's runtime isolates VRCFaceTracking from it, run this command in a terminal and paste its **printed line** into VRCFaceTracking’s Steam launch options. Preserve any other options you need. Start tracking before launching the app so the directory exists.

```sh
frames="${SRANIPAL_LINUX_FRAME_DIR:-${XDG_RUNTIME_DIR:?}/sranipal-linux}"
printf 'PRESSURE_VESSEL_FILESYSTEMS_RO="%s" SRANIPAL_LINUX_FRAME_DIR="%s" %%command%%\n' "$frames" "$frames"
```

## Startup and recovery

The Linux patch waits for late producers by default. Eye and facial connections initialize independently. If one channel stalls, updates for that channel are marked invalid while the other can continue. To opt out of delayed startup, set `SRANIPAL_LINUX_WAIT_FOR_PRODUCER=0` for VRCFaceTracking. Use the same runtime directory on both sides. A running process alone does not establish that fresh frames are reaching the avatar.
