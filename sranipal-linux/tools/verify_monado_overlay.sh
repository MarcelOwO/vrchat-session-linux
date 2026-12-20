#!/usr/bin/env bash
# Run the production overlay and Khronos HelloXR together on a private simulated HMD.
set -eu

usage() {
    echo "Usage: $0 [--sdk | --dashboard] [monado-install-prefix] [path-to-hello_xr]"
    echo "Requires bwrap, Xvfb, Mesa lavapipe, CMake, the project's Python venv and OpenXR/EGL/GL development files."
    echo "--dashboard drives the first-use page with controllers on Monado’s private Remote HMD driver."
    echo "--sdk also exercises LaunchEyeCalibration and requires the offline Rust test build dependencies."
}
if [[ ${1:-} == --help ]]; then usage; exit 0; fi
sdk=0
scene=monado_overlay_scene.py
case ${1:-} in
    --dashboard) scene=monado_dashboard_scene.py; shift ;;
    --sdk) sdk=1; shift ;;
esac
if (( $# > 2 )); then usage >&2; exit 2; fi
project=$(cd "$(dirname "$0")/.." && pwd -P)
prefix=$(realpath "${1:-/usr}")
hello=${2:-$(command -v hello_xr || true)}
icds=(/usr/share/vulkan/icd.d/lvp_icd*.json)
icd=${icds[0]}
for file in "$prefix/bin/monado-service" "$prefix/bin/monado-ctl" "$project/.venv/bin/python"; do
    [[ -x $file ]] || { echo "Missing executable: $file" >&2; exit 2; }
done
[[ -n $hello && -x $hello ]] || { echo "Supply the path to the Khronos hello_xr executable." >&2; exit 2; }
[[ -f $prefix/share/openxr/1/openxr_monado.json && -f $icd ]] || {
    echo "Monado runtime manifest or lavapipe Vulkan driver missing." >&2; exit 2;
}
fixture_mount=()
if (( sdk )); then
    fixture=$(PYTHONPATH="$project/src:$project/tests" "$project/.venv/bin/python" -B -c \
        'from test_rust_eye_acquisition import fixture_binary; print(fixture_binary())')
    fixture_mount=(--ro-bind "$fixture" /usb-fixture)
fi
# Bind inputs separately so both CMake targets build into a private, writable tree,
# including on a checkout that has never had a host-side build/ directory.
project_mounts=()
for input in .venv src tests tools native rust systemd CMakeLists.txt; do
    project_mounts+=(--ro-bind "$project/$input" "/project/$input")
done
if [[ $project != /project ]]; then
    # Installed venv console scripts use the original absolute interpreter path.
    project_mounts+=(--symlink /project "$project")
fi
# No host runtime sockets, D-Bus, X display, IPC, USB devices or GPU nodes are mounted.
exec timeout -k 3s 90s bwrap --unshare-all --die-with-parent --new-session \
    --ro-bind /usr /usr --ro-bind /bin /bin --ro-bind /etc /etc --ro-bind /lib /lib --ro-bind-try /lib64 /lib64 \
    --dev /dev --proc /proc --tmpfs /tmp --dir /sys --dir /run \
    --ro-bind "$prefix" /monado --dir /project "${project_mounts[@]}" --tmpfs /project/build \
    --ro-bind "$(realpath "$hello")" /hello_xr "${fixture_mount[@]}" \
    --dir /tmp/user --dir /tmp/home --chdir /project --clearenv \
    --setenv HOME /tmp/home --setenv XDG_RUNTIME_DIR /tmp/user --setenv DISPLAY :89 \
    --setenv PATH /monado/bin:/usr/bin --setenv XR_RUNTIME_JSON /monado/share/openxr/1/openxr_monado.json \
    --setenv VK_DRIVER_FILES "$icd" --setenv VK_ICD_FILENAMES "$icd" --setenv LIBGL_ALWAYS_SOFTWARE 1 \
    --setenv EGL_PLATFORM surfaceless --setenv SIMULATED_ENABLE 1 --setenv XRT_COMPOSITOR_FORCE_XCB 1 \
    --setenv XRT_COMPOSITOR_SCALE_PERCENTAGE 40 --setenv OPENBLAS_NUM_THREADS 1 --setenv LP_NUM_THREADS 2 \
    --setenv PYTHONPATH /project/src:/project/tests /project/.venv/bin/python -B "/project/tests/$scene"
