#!/usr/bin/env bash
set -euo pipefail

export PATH="$PATH:$HOME/.cargo/bin"
launcher_dir="$(dirname -- "$(realpath -- "${BASH_SOURCE[0]}")")"
power_helper="$launcher_dir/lighthouse-power.py"
tracking_launcher="$launcher_dir/start-rust-face-tracking"
config_dir="${XDG_CONFIG_HOME:-$HOME/.config}"
envision_data="${XDG_DATA_HOME:-$HOME/.local/share}/envision"
runtime_dir="${XDG_RUNTIME_DIR:-/run/user/$UID}"
runtime_socket="$runtime_dir/monado_comp_ipc"
session_name=vrchat-session-linux
rig_file="$config_dir/$session_name/rig.json"
log_dir="${XDG_STATE_HOME:-$HOME/.local/state}/$session_name"
mode="${1:-}"
envision_pid=
wayvr_pid=
overlay_state=
power_pid=
failure=
stations=()
session="VIVE_LAUNCHER_PID=$$"
runtime_session="VIVE_RUNTIME_PID=$$"
targets=("$session")
runtime_files=()
runtime_before=()
declare -A pending_until=()
steam_start_timeout=180

report() {
    if [[ $mode == --service && -n ${events_file:-} ]]; then
        printf '@vrchat %s\n' "$*" >>"$events_file"
    elif [[ $mode == --quickshell ]]; then
        printf '@vrchat %s\n' "$*"
    fi
}

fail() {
    failure=$*
    report "error $failure"
    printf '%s\n' "$failure" >&2
    exit 1
}

load_rig() {
    local settings prefix
    local -a fields=()
    command -v jq >/dev/null || fail "Could not find jq."
    if [[ -e $rig_file || -L $rig_file ]]; then
        [[ -f $rig_file && -r $rig_file ]] || fail "Cannot read $rig_file."
        # Parse a single snapshot. Never source user settings as shell code.
        settings=$(jq -ers '
            def count($key; $min):
                if has($key) | not then 0
                elif (.[$key] | type == "number" and . == floor and . >= $min and . <= 2147483647)
                then .[$key] | floor
                else error("Invalid count for " + $key) end;
            def path($key):
                if has($key) | not then ""
                elif (.[$key] | type == "string" and startswith("/") and (test("[[:cntrl:]]") | not))
                then .[$key]
                else error($key + " must be an absolute path") end;
            if length != 1 or (.[0] | type) != "object" then error("Expected one JSON object") else .[0] end
            | {manage_stations: true, profile: "lighthouse-default"} + .
            | if (.manage_stations | type) != "boolean" then error("manage_stations must be boolean")
              elif (.profile | type != "string" or (test("^[A-Za-z0-9][A-Za-z0-9_.-]*\\z") | not))
              then error("profile must be an Envision profile ID")
              else . end
            | count("controllers"; 0), count("trackers"; 0), count("stations"; 1),
              .manage_stations, .profile, path("monado_dir"), path("xrizer_dir"), path("legacy_lock"), path("steam_root")
        ' "$rig_file") || fail "Check device requirements and paths in $rig_file."
        mapfile -t fields <<< "$settings"
    fi
    required_controllers=${fields[0]:-0}
    required_trackers=${fields[1]:-0}
    expected_stations=${fields[2]:-0}
    manage_stations=${fields[3]:-true}
    profile=${fields[4]:-lighthouse-default}
    # Envision stores built-in profile prefixes with an underscore, custom ones by UUID.
    prefix=${profile/%-default/_default}
    monado=${fields[5]:-"$envision_data/prefixes/$prefix"}
    xrizer="$envision_data/ovr_comp/target/release"
    if [[ $profile != *-default && -d $envision_data/$profile/xrizer/target/release ]]; then
        xrizer="$envision_data/$profile/xrizer/target/release"
    fi
    xrizer=${fields[6]:-"$xrizer"}
    legacy_lock=${fields[7]:-}
    steam_install=${fields[8]:-}
    report "requirements $required_controllers $required_trackers"
}

check_installation() {
    local command
    for command in envision steam python3 pgrep pkill flock timeout; do
        command -v "$command" >/dev/null || fail "Could not find $command."
    done
    if [[ ! -x $tracking_launcher ]] || ! "$tracking_launcher" --check >/dev/null; then
        fail "The Rust face-tracking launcher or its dependencies are missing."
    fi
    [[ -x $monado/bin/monado-ctl && -r $monado/share/openxr/1/openxr_monado.json &&
       -r $xrizer/bin/linux64/vrclient.so ]] ||
        fail "Envision profile $profile needs working Monado and Xrizer builds. Check monado_dir and xrizer_dir in $rig_file."
    if [[ $manage_stations == true ]]; then
        command -v lighthouse-manager >/dev/null || fail "Install lighthouse-manager or disable manage_stations in $rig_file."
        if [[ ! -r $power_helper ]] || ! python3 -c 'import dbus'; then
            fail "The Lighthouse power helper or its Python D-Bus dependency is missing."
        fi
    fi
    if [[ -n $legacy_lock && ( ! -f $legacy_lock || ! -r $legacy_lock ) ]]; then
        fail "Check legacy_lock in $rig_file. The configured file must be readable."
    fi
    jq -e '.profiles_enabled and .global_preferences.xrservice_type == "Monado"
           and .global_preferences.ovr_comp == "Xrizer"' "$config_dir/envision/envision.json" >/dev/null ||
        fail "Enable profiles and select Monado with Xrizer in Envision."
}

steamvr_running() {
    pgrep -u "$UID" -x 'vrserver|vrmonitor|vrcompositor|vrstartup' >/dev/null ||
        running SteamAppId=250820
}

require_steamvr_closed() {
    if steamvr_running; then
        fail "SteamVR is running. Exit SteamVR and try again. Steam can stay open."
    fi
}

require_xrizer() {
    local registered active_xr
    registered=$(jq -er '.runtime[0]' "$config_dir/openvr/openvrpaths.vrpath") ||
        fail "Envision did not register an OpenVR runtime. Check its window and relaunch."
    [[ $(realpath -m -- "$registered") == "$(realpath -m -- "$xrizer")" ]] ||
        fail "Xrizer is no longer the active OpenVR runtime. Close SteamVR and relaunch."
    active_xr=$(realpath -e -- "$config_dir/openxr/1/active_runtime.json") ||
        fail "Envision did not activate its OpenXR runtime. Check its window and relaunch."
    [[ $active_xr == "$(realpath -e -- "$monado/share/openxr/1/openxr_monado.json")" ]] ||
        fail "Envision's Monado build is no longer the active OpenXR runtime."
}

confirm_devices_powered() {
    local prompt="Turn on your controllers and trackers. Check the device LEDs before continuing."
    if (( required_controllers || required_trackers )); then
        prompt+=" Required minimums: $required_controllers Knuckles controllers, $required_trackers Vive trackers."
    fi
    report "phase confirm"
    if [[ $mode == --app-menu ]]; then
        zenity --question --title="Start VRChat Session" --text="$prompt" \
            --ok-label="Start Envision" --cancel-label="Cancel" --default-cancel 8>&- 9>&-
    elif [[ $mode == --quickshell ]]; then
        local answer
        read -r answer && [[ $answer == ready ]]
    elif [[ $mode == --service ]]; then
        echo "$prompt"
        until [[ -e $RUNTIME_DIRECTORY/confirm-$INVOCATION_ID ]]; do
            sleep 0.25
        done
    else
        echo "$prompt"
        echo "Press Enter to start Envision, or Ctrl+C to cancel."
        read -r
    fi
}

wait_for_monado_devices() {
    local deadline=$((SECONDS + 45)) devices counts controllers=0 trackers=0 ready=0
    echo "Waiting for Monado's device list…"
    while (( SECONDS < deadline )); do
        require_steamvr_closed
        kill -0 "$envision_pid" 2>/dev/null || fail "Envision closed during startup."
        if [[ -S $runtime_socket ]] &&
            devices=$(timeout 3 "$monado/bin/monado-ctl" 2>/dev/null); then
            # A socket and empty output do not indicate readiness, even with no minimums.
            counts=$(awk '
                /^Devices:/ { in_devices = 1; next }
                in_devices && /^[[:space:]]*id:[[:space:]]*[0-9]+.*"[^"]+"/ {
                    seen = 1
                    if (tolower($0) ~ /"[^"]*(knuckles|index controller)/) controllers++
                    if (tolower($0) ~ /"[^"]*vive tracker/) trackers++
                }
                END { print seen + 0, controllers + 0, trackers + 0 }
            ' <<< "$devices")
            read -r ready controllers trackers <<< "$counts"
            if (( ready )); then report "devices $controllers $trackers"; fi
            if (( ready && controllers >= required_controllers && trackers >= required_trackers )); then
                echo "Monado detected $controllers Knuckles controllers and $trackers Vive trackers."
                return
            fi
        fi
        sleep 1
    done
    (( ready )) || fail "Monado did not report a device list. Check the headset and Envision."
    fail "Monado detected $controllers Knuckles controllers and $trackers Vive trackers. Required minimums: $required_controllers and $required_trackers. Check the device LEDs and dongles."
}

managed_stations() {
    # In lighthouse-manager 0.2.0 the JSON array is prefixed with a debug log header.
    local listing
    listing=$(timeout 10 env RUST_LOG=debug lighthouse-manager list --managed --json) || return
    printf '%s\n' "$listing" |
        sed -n '
            s/^.* DEBUG \[/[/
            /^[[:space:]]*\[.*\][[:space:]]*$/ { p; d; }
            /^[[:space:]]*\[/,/^[[:space:]]*\]/p
        ' |
        jq -ers '
            if length != 1 or (.[0] | type) != "array" then error("Expected one managed station list") else .[0] end
            | . as $stations
            | ($stations | map(.address | ascii_upcase)) as $macs
            | if ($stations | length) > 0
                 and ($stations | all(.managed == true and (.name | startswith("LHB-"))))
                 and ($macs | all(test("^([0-9A-F]{2}:){5}[0-9A-F]{2}\\z")))
                 and ($macs | unique | length) == ($stations | length)
              then $macs[]
              else error("Expected distinct managed V2 lighthouses. Check lighthouse-manager list --managed.")
              end'
}

running() {
    pgrep -u "$UID" --env "$1" >/dev/null
}

start_steam_app() {
    local id=$1 tag="SteamAppId=$1"
    steam_request_pid=
    if running "$tag"; then
        echo "Steam app $id is already running."
        return
    fi
    require_steamvr_closed
    require_xrizer
    targets+=("$tag")
    pending_until[$tag]=$((SECONDS + steam_start_timeout))
    echo "Requesting Steam app $id…"
    if [[ $mode == --service ]]; then
        # Steam may itself start here. Keep the Steam client outside this service's cgroup.
        systemd-run --user --scope --collect --quiet -- steam -applaunch "$id" 8>&- 9>&- &
    else
        steam -applaunch "$id" 8>&- 9>&- &
    fi
    steam_request_pid=$!
}

wait_for_steam_app() {
    local tag="SteamAppId=$1" name=$2
    local deadline=${pending_until[$tag]:-$((SECONDS + steam_start_timeout))}
    # Steam's command can finish before the application's processes appear.
    until running "$tag"; do
        require_steamvr_closed
        if [[ -n $steam_request_pid ]] && ! kill -0 "$steam_request_pid" 2>/dev/null; then
            if ! wait "$steam_request_pid"; then
                unset 'pending_until[$tag]'
                fail "Steam could not start $name."
            fi
            steam_request_pid=
        fi
        if (( SECONDS >= deadline )); then
            fail "$name did not appear within three minutes. Check Steam for an update or a launch prompt."
        fi
        sleep 1
    done
    unset 'pending_until[$tag]'
    require_steamvr_closed
    require_xrizer
    echo "$name is running."
}

audio_action() {
    local message
    [[ $mode == --service ]] || return 0
    if message=$(timeout 12 python3 "$launcher_dir/session_audio.py" "$1" 2>&1); then
        if [[ -n $message ]]; then
            echo "Audio: $message"
            report "audio ok $message"
        fi
    else
        echo "Audio: ${message:-The audio request timed out.}"
        report "audio warning ${message:-The audio request timed out.}"
    fi
}

overlay_status() {
    if [[ $overlay_state != "$1" ]]; then
        overlay_state=$1
        report "overlay $1"
    fi
}

launch_wayvr() {
    if pgrep -u "$UID" -x wayvr >/dev/null; then
        overlay_status external
        echo "WayVR is already running outside this session."
        return
    fi
    env "$session" XR_RUNTIME_JSON="$monado/share/openxr/1/openxr_monado.json" \
        wayvr --openxr 8>&- 9>&- &
    wayvr_pid=$!
}

check_wayvr() {
    if [[ -n $wayvr_pid ]] && kill -0 "$wayvr_pid" 2>/dev/null; then
        overlay_status running
    elif pgrep -u "$UID" -x wayvr >/dev/null; then
        wayvr_pid=
        overlay_status external
    elif [[ $overlay_state != unavailable ]]; then
        wayvr_pid=
        overlay_status unavailable
        echo "WayVR is unavailable. Continuing without the overlay."
    fi
}

restart_wayvr() {
    local deadline
    if [[ $overlay_state == external ]]; then
        echo "Leaving the external WayVR process alone."
        return
    fi
    if steamvr_running || [[ ! -S $runtime_socket ]] || ! kill -0 "$envision_pid" 2>/dev/null; then
        echo "Cannot restart WayVR. Check Envision, Monado and SteamVR."
        report "overlay_error Check Envision, Monado and SteamVR before restarting WayVR."
        return
    fi
    if [[ -n $wayvr_pid ]]; then
        # Never signal a pre-existing overlay or a recycled PID.
        if ! grep -zFxq -- "$session" "/proc/$wayvr_pid/environ" 2>/dev/null; then
            echo "Could not verify ownership of WayVR. Restart skipped."
            report "overlay_error Could not verify ownership of WayVR."
            return
        fi
        overlay_status restarting
        kill -TERM "$wayvr_pid" 2>/dev/null || :
        deadline=$((SECONDS + 5))
        while kill -0 "$wayvr_pid" 2>/dev/null; do
            if (( SECONDS >= deadline )); then
                echo "WayVR did not stop. Skipping restart to avoid a second overlay."
                report "overlay_error WayVR did not stop. No second overlay was started."
                check_wayvr
                return
            fi
            sleep 0.1
        done
        wayvr_pid=
    fi
    overlay_status restarting
    launch_wayvr
    sleep 1
    check_wayvr
}

session_requests() {
    local action request
    check_wayvr
    for action in restart-wayvr switch-audio restore-audio; do
        request="$RUNTIME_DIRECTORY/$action-$INVOCATION_ID"
        [[ -f $request ]] || continue
        case "$action" in
            restart-wayvr) report "overlay_error clear"; restart_wayvr ;;
            switch-audio) audio_action switch ;;
            restore-audio) audio_action restore ;;
        esac
        report "handled $action"
        unlink -- "$request" || :
    done
}

wait_for_vrchat_exit() {
    local tag=SteamAppId=438100 last_seen=$SECONDS
    # Allow brief gaps while Steam or Proton hands the app to its next process.
    while (( SECONDS - last_seen < 3 )); do
        sleep 1
        if running "$tag"; then
            if [[ $mode == --service ]]; then session_requests; fi
            last_seen=$SECONDS
        fi
    done
    echo "VRChat has closed."
}

sleep_stations() {
    if steamvr_running; then
        echo "SteamVR is running. Leaving the Lighthouses on."
        return 2
    fi
    python3 "$power_helper" off "${stations[@]}"
}

stop_apps() {
    local tag active waiting announced=0 deadline=$((SECONDS + 20))
    local -A signalled=()
    while :; do
        active=0
        waiting=0
        for tag in "${targets[@]}"; do
            if running "$tag"; then
                active=1
                unset 'pending_until[$tag]'
                if [[ -z ${signalled[$tag]:-} ]]; then
                    if pkill -TERM -u "$UID" --env "$tag"; then
                        signalled[$tag]=1
                        deadline=$((SECONDS + 20))
                    fi
                fi
            elif (( SECONDS < ${pending_until[$tag]:-0} )); then
                # Steam can return before the game's processes exist.
                waiting=1
            fi
        done
        if (( ! active && ! waiting )); then return 0; fi
        if (( waiting && ! announced )); then
            echo "Waiting for pending Steam launches so they can be stopped…"
            announced=1
        fi
        (( waiting || SECONDS < deadline )) || break
        sleep 0.25
    done
    for tag in "${targets[@]}"; do
        if running "$tag"; then
            pkill -KILL -u "$UID" --env "$tag" || :
        fi
    done
    # Signal delivery can finish after pkill returns.
    local remaining=()
    deadline=$((SECONDS + 2))
    while :; do
        remaining=()
        for tag in "${targets[@]}"; do
            if running "$tag"; then remaining+=("$tag"); fi
        done
        (( ${#remaining[@]} )) || return 0
        (( SECONDS < deadline )) || break
        sleep 0.25
    done
    printf 'Still running after shutdown: %s\n' "${remaining[@]}" >&2
    return 1
}

close_envision() {
    local address deadline
    if [[ -z $envision_pid ]] || ! kill -0 "$envision_pid" 2>/dev/null; then
        return
    fi
    # Envision's quit action belongs to its GTK window. A normal window close
    # lets Envision restore the runtime registrations it changed.
    if command -v hyprctl >/dev/null &&
        address=$(timeout 3 hyprctl -j clients | jq -er --argjson pid "$envision_pid" '
            first(.[] | select(.pid == $pid and (.class | startswith("org.gabmus.envision"))))
            | .address | select(test("^0x[0-9a-fA-F]+$"))
        ') &&
        timeout 3 hyprctl dispatch "hl.dsp.window.close({ window = \"address:$address\" })" >/dev/null; then
        deadline=$((SECONDS + 7))
        while kill -0 "$envision_pid" 2>/dev/null && (( SECONDS < deadline )); do
            sleep 0.25
        done
    fi
}

stop_runtime() {
    local deadline
    close_envision
    if ! running "$runtime_session"; then return 0; fi

    # If the window could not close normally, let Envision observe Monado
    # stopping so it has a chance to restore the previous runtime files.
    echo "Envision is still running. Requesting shutdown of its Monado service."
    pkill -TERM -u "$UID" --env "$runtime_session" -x monado-service || :
    deadline=$((SECONDS + 4))
    while pgrep -u "$UID" --env "$runtime_session" -x monado-service >/dev/null &&
        (( SECONDS < deadline )); do
        sleep 0.25
    done
    sleep 0.5
    close_envision
    if ! running "$runtime_session"; then return 0; fi
    pkill -TERM -u "$UID" --env "$runtime_session" || :
    deadline=$((SECONDS + 4))
    while running "$runtime_session" && (( SECONDS < deadline )); do
        sleep 0.25
    done
    if running "$runtime_session"; then
        pkill -KILL -u "$UID" --env "$runtime_session" || :
        sleep 0.25
    fi
    ! running "$runtime_session"
}

fingerprint() {
    local path=$1
    if [[ -L $path ]]; then
        printf 'link %s\n' "$(readlink -- "$path")"
    elif [[ -f $path ]]; then
        sha256sum -- "$path"
    elif [[ -e $path ]]; then
        stat -c '%F' -- "$path"
    else
        printf 'absent\n'
    fi
}

snapshot_runtime() {
    local steam_root path
    steam_root=${steam_install:-"$HOME/.steam/root"}
    if [[ -z $steam_install && ! -d $steam_root ]]; then
        steam_root="${XDG_DATA_HOME:-$HOME/.local/share}/Steam"
    fi
    steam_root="$(realpath -m -- "$steam_root")"
    runtime_files=("$config_dir/openxr/1/active_runtime.json" "$config_dir/openvr/openvrpaths.vrpath")
    for path in "$steam_root"/steamapps/common/SteamLinuxRuntime_{sniper,soldier}/_v2-entry-point; do
        if [[ -e $path || -L $path ]]; then runtime_files+=("$path"); fi
    done
    for path in "${runtime_files[@]}"; do
        runtime_before+=("$(fingerprint "$path")")
    done
}

verify_runtime_restored() {
    local i result=0
    for i in "${!runtime_files[@]}"; do
        if [[ $(fingerprint "${runtime_files[i]}") != "${runtime_before[i]}" ]]; then
            printf 'Runtime setting differs from before startup: %s\n' "${runtime_files[i]}" >&2
            result=1
        fi
    done
    if (( result == 0 && ${#runtime_files[@]} > 0 )); then
        echo "Envision restored the pre-session runtime files."
    fi
    return "$result"
}

cleanup() {
    local status=$?
    trap - EXIT
    trap '' INT TERM HUP
    report "phase stopping"
    echo "Stopping the VR session…"
    if [[ $mode == --service && -f $RUNTIME_DIRECTORY/audio-$INVOCATION_ID ]]; then
        audio_action restore
    fi
    if [[ -n $power_pid ]] && kill -0 "$power_pid" 2>/dev/null; then
        kill -TERM "$power_pid" 2>/dev/null || :
        wait "$power_pid" || :
    fi
    if ! stop_apps; then
        echo "Some VR processes could not be stopped." >&2
        if [[ -z $failure ]]; then report "error Some VR processes could not be stopped."; fi
        status=1
    fi
    if ! stop_runtime; then
        echo "Could not stop the Envision runtime." >&2
        if [[ -z $failure ]]; then report "error Could not stop the Envision runtime."; fi
        status=1
    fi
    if ! verify_runtime_restored; then
        if [[ -z $failure ]]; then report "error Envision did not restore the previous runtime settings. See the session log."; fi
        status=1
    fi
    if (( ${#stations[@]} )) && ! steamvr_running; then
        echo "Checking sleep for ${#stations[@]} lighthouses…"
        if sleep_stations; then
            echo "All managed lighthouses confirmed asleep."
            report "stations asleep"
        else
            echo "Could not confirm sleep for every lighthouse." >&2
            if [[ -z $failure ]]; then report "error Could not confirm sleep for every Lighthouse."; fi
            status=1
        fi
    fi
    report "exit $status"
    if (( status != 0 )) && [[ $mode == --app-menu ]]; then
        zenity --error --title="VRChat Session" --no-markup \
            --text="${failure:-The VR session ended with an error.}

Log
$log_file" 8>&- 9>&- || :
    fi
    exit "$status"
}

case "$mode" in
    --help|-h)
        printf 'Usage: %s [--check | --bluetooth | --devices | --app-menu | --quickshell]\n' "${0##*/}"
        exit 0
        ;;
    ""|--check|--bluetooth|--devices|--app-menu|--quickshell|--service) ;;
    *) fail "Unknown option $mode. Run with --help." ;;
esac

if [[ $mode == --service ]]; then
    if [[ ! ${INVOCATION_ID:-} =~ ^[[:xdigit:]]{32}$ || ! -d ${RUNTIME_DIRECTORY:-} ]]; then
        fail "Use vrchat-sessionctl start to start the user service."
    fi
    umask 077
    mkdir -p -- "$log_dir"
    log_file="$log_dir/service-$INVOCATION_ID.log"
    events_file="$log_dir/service-$INVOCATION_ID.events"
    : >"$events_file"
    exec >>"$log_file" 2>&1
    printf '%s\n' "$INVOCATION_ID" >"$log_dir/latest-service.tmp"
    mv -fT -- "$log_dir/latest-service.tmp" "$log_dir/latest-service"
    report "phase preflight"
elif [[ $mode == --quickshell || $mode == --app-menu ]]; then
    if [[ $mode == --app-menu ]]; then
        command -v zenity >/dev/null || fail "Could not find zenity."
    fi
    umask 077
    mkdir -p -- "$log_dir"
    log_file=$(mktemp "$log_dir/session-XXXXXXXX.log")
    if [[ $mode == --quickshell ]]; then
        report "log $log_file"
        exec > >(tee -a -- "$log_file") 2>&1
    else
        exec >>"$log_file" 2>&1
    fi
fi

if [[ $mode == --devices ]]; then
    load_rig
    [[ -S $runtime_socket ]] || fail "Monado is offline. Start Envision to inspect connected devices."
    exec timeout 4 "$monado/bin/monado-ctl"
fi
if [[ $mode == --bluetooth ]]; then
    adapters=$(timeout 5 busctl --system --json=short call org.bluez / org.freedesktop.DBus.ObjectManager GetManagedObjects |
        jq -r '.data[] | to_entries[]
            | select(.value["org.bluez.Adapter1"])
            | .key | split("/") | last') ||
        fail "Could not query the Bluetooth service."
    [[ -n $adapters ]] || fail "BlueZ sees no Bluetooth adapters."
    powered=0
    while IFS= read -r adapter; do
        state=$(timeout 3 busctl --system get-property org.bluez "/org/bluez/$adapter" org.bluez.Adapter1 Powered)
        if [[ $state == 'b true' ]]; then
            echo "$adapter is powered on."
            powered=1
        else
            echo "$adapter is powered off."
        fi
    done <<< "$adapters"
    (( powered )) || fail "Turn on a Bluetooth adapter before starting the session."
    exit 0
fi

if [[ $mode != --check ]]; then trap cleanup EXIT; fi
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

load_rig
check_installation
require_steamvr_closed
inventory=()
if [[ $manage_stations == true ]]; then
    addresses=$(managed_stations) ||
        fail "Cannot read a valid managed V2 station list. Check Bluetooth and lighthouse-manager list --managed, or disable manage_stations in $rig_file."
    mapfile -t inventory <<< "$addresses"
    if (( expected_stations && ${#inventory[@]} != expected_stations )); then
        fail "Expected $expected_stations managed stations but found ${#inventory[@]}. Check lighthouse-manager list --managed."
    fi
fi
report "station_count ${#inventory[@]}"
if [[ $mode == --check ]]; then
    echo "Launcher dependencies verified. Managed base stations: ${#inventory[@]}."
    echo "SteamVR is closed."
    exit 0
fi

exec 9>>"$runtime_dir/$session_name.lock" || fail "Cannot open the session lock in $runtime_dir."
flock -n 9 || fail "A VRChat session is already starting or running."
if [[ -n $legacy_lock ]]; then
    # Optional interoperability with another launcher managing the same rig.
    exec 8<"$legacy_lock" || fail "Cannot open the configured legacy lock."
    flock -n 8 || fail "Another launcher is using this rig."
fi
require_steamvr_closed
if pgrep -u "$UID" -x 'envision|monado-service' >/dev/null || running SteamAppId=438100; then
    fail "Close Envision, Monado, and any running VRChat session before using this launcher."
fi

if (( ${#inventory[@]} )); then
    # Cleanup must never power down stations after a diagnostic or failed preflight.
    stations=("${inventory[@]}")
    report "phase stations"
    echo "Waking ${#stations[@]} lighthouses and checking their power states…"
    python3 "$power_helper" on "${stations[@]}" 8>&- 9>&- &
    power_pid=$!
    wait "$power_pid" || fail "Could not confirm every managed Lighthouse is awake."
    power_pid=
    report "stations awake"
    echo "All managed lighthouses confirmed awake."
else
    echo "Base station management disabled."
fi
if ! confirm_devices_powered; then
    echo "Startup canceled."
    exit 0
fi
require_steamvr_closed
if pgrep -u "$UID" -x 'envision|monado-service' >/dev/null; then
    fail "Envision or Monado started while you were getting ready. Close it and retry."
fi

echo "Starting Envision with profile $profile…"
report "phase monado"
snapshot_runtime
env "$runtime_session" envision --profile "$profile" --start 8>&- 9>&- &
envision_pid=$!
wait_for_monado_devices
require_xrizer

report "phase overlay"
audio_action start
launch_wayvr
if ! "$tracking_launcher" --running; then
    env "$session" "$tracking_launcher" 8>&- 9>&- &
    tracking_pid=$!
else
    echo "The Rust face-tracking engine is already running. Reusing it for this session."
fi
sleep 1
check_wayvr
if [[ -n ${tracking_pid:-} ]] && ! kill -0 "$tracking_pid" 2>/dev/null && ! "$tracking_launcher" --running; then
    fail "The Linux face tracker exited during startup."
fi
report "phase face"
start_steam_app 3329480  # VRCFaceTracking
wait_for_steam_app 3329480 VRCFaceTracking
report "phase game"
start_steam_app 438100   # VRChat
wait_for_steam_app 438100 VRChat

report "phase running"
echo "Closing VRChat ends the session."
wait_for_vrchat_exit
