# ios-toolkit/build-lifecycle.sh — generic app process/install/launch/redeploy
# Provides: _app_running, _wait_for_app, _terminate_app, _install_app, _prune_model_cache, _launch_app, _redeploy
# Depends on: BUNDLE_ID, APP_EXECUTABLE, SIM_ID, SIM_NAME (build.sh)
# Depends on: _TARGET_SDK, _TARGET_NAME, _TARGET_DEST, DEVICE_UDID (build.sh)
# Depends on: _find_app, _do_build (build.sh)
# Depends on: LAUNCH_POLL_INTERVAL, LAUNCH_TIMEOUT_TICKS, REDEPLOY_GAP (build.sh)

# ── Unified process checks ──────────────────────────────────────────

_app_running() {
    case "$_TARGET_SDK" in
        iphonesimulator)
            xcrun simctl listapps booted 2>/dev/null | grep -q "$BUNDLE_ID"
            ;;
        iphoneos)
            [[ -z "${DEVICE_UDID:-}" ]] && return 1
            xcrun devicectl device info processes --device "$DEVICE_UDID" 2>/dev/null \
                | grep -q "${APP_EXECUTABLE}.app/$APP_EXECUTABLE"
            ;;
    esac
}

_wait_for_app() {
    if [[ -z "${DEVICE_UDID:-}" && "$_TARGET_SDK" == "iphoneos" ]]; then
        echo "  Device UDID unknown, skipping launch check."
        return 0
    fi
    local waited=0
    while [[ $waited -lt $LAUNCH_TIMEOUT_TICKS ]]; do
        if _app_running; then
            echo "  App running on $_TARGET_NAME."
            return 0
        fi
        sleep "$LAUNCH_POLL_INTERVAL"
        waited=$((waited + 1))
    done
    echo "  App may still be launching on $_TARGET_NAME (timed out)."
    return 0
}

_terminate_app() {
    case "$_TARGET_SDK" in
        iphonesimulator)
            xcrun simctl terminate "$SIM_ID" "$BUNDLE_ID" 2>/dev/null || true
            ;;
        iphoneos)
            [[ -z "${DEVICE_UDID:-}" ]] && return
            local pid
            pid=$(xcrun devicectl device info processes --device "$DEVICE_UDID" 2>/dev/null \
                | grep "${APP_EXECUTABLE}.app/$APP_EXECUTABLE" | head -1 | awk '{print $1}' || true)
            [[ -n "$pid" ]] && xcrun devicectl device process terminate --device "$DEVICE_UDID" --pid "$pid" 2>/dev/null || true
            ;;
    esac
}

# ── Unified install ─────────────────────────────────────────────────

_install_app() {
    local app_path
    app_path=$(_find_app)
    if [[ -z "$app_path" ]]; then
        echo "✗ Could not find ${APP_EXECUTABLE}.app. Build first."
        return 1
    fi

    case "$_TARGET_SDK" in
        iphonesimulator)
            # A launch of the build already installed there keeps that copy:
            # installing it again only costs time.
            local stamp fingerprint
            stamp="$(dirname "$app_path")/.installed-$SIM_ID"
            fingerprint=$(find "$app_path" -type f -print0 | xargs -0 stat -f '%m %z %N' | shasum)
            if [[ -f "$stamp" && "$(cat "$stamp")" == "$fingerprint" ]] \
                && xcrun simctl get_app_container "$SIM_ID" "$BUNDLE_ID" >/dev/null 2>&1; then
                return 0
            fi
            if xcrun simctl install "$SIM_ID" "$app_path" 2>/dev/null; then
                echo "$fingerprint" > "$stamp"
            fi
            ;;
        iphoneos)
            [[ -z "${DEVICE_UDID:-}" ]] && { echo "✗ Device UDID unknown."; return 1; }
            echo "→ Installing on $_TARGET_NAME"
            local out
            out=$(xcrun devicectl device install app --device "$DEVICE_UDID" "$app_path" 2>&1)
            if echo "$out" | grep -q "App installed"; then
                echo "✓ Installed"
            else
                echo "✗ Install failed:"
                echo "$out" | tail -5
                return 1
            fi
            ;;
    esac
}

# ── Compiled model cache ────────────────────────────────────────────

# Core ML compiles an app's models into Caches/com.apple.e5rt.e5bundlecache,
# keyed by where the model lies. Every simulator install moves the app, so
# each one leaves a copy that is never read again. The copies from the
# newest launch (written within ten minutes of the newest one) stay.
_prune_model_cache() {
    local data cache newest dir mtime removed=0 freed=0 size
    data=$(xcrun simctl get_app_container "$SIM_ID" "$BUNDLE_ID" data 2>/dev/null) || return 0
    while IFS= read -r cache; do
        newest=$(find "$cache" -mindepth 2 -maxdepth 2 -type d -exec stat -f %m {} + 2>/dev/null | sort -n | tail -1 || true)
        [[ -z "$newest" ]] && continue
        while IFS= read -r dir; do
            mtime=$(stat -f %m "$dir" 2>/dev/null) || continue
            if (( mtime < newest - 600 )); then
                size=$(du -sk "$dir" 2>/dev/null | cut -f1) || continue
                [[ -n "$size" ]] || continue
                rm -rf "$dir"
                removed=$((removed + 1))
                freed=$((freed + size))
            fi
        done < <(find "$cache" -mindepth 2 -maxdepth 2 -type d)
    done < <(find "$data/Library/Caches" -maxdepth 2 -type d -name com.apple.e5rt.e5bundlecache 2>/dev/null)
    if (( removed > 0 )); then
        echo "  Removed $removed old compiled model copies ($((freed / 1024)) MB)."
    fi
}

# ── Unified launch ──────────────────────────────────────────────────

# Brings Device Hub forward, where the booted simulator shows. A
# devices:// link would open the simulator in a window of its own as well.
_open_simulator_gui() {
    open -a DeviceHub 2>/dev/null || open -a Simulator 2>/dev/null || true
}

_launch_app() {
    echo "→ Launching on $_TARGET_NAME"
    local out
    case "$_TARGET_SDK" in
        iphonesimulator)
            if ! xcrun simctl list devices booted | grep -q "$SIM_ID"; then
                xcrun simctl boot "$SIM_ID"
            fi
            _prune_model_cache
            _install_app
            if [[ -n "${_SCRIPT_CONFIG_FILE:-}" ]]; then
                local data_dir
                data_dir=$(xcrun simctl get_app_container "$SIM_ID" "$BUNDLE_ID" data 2>/dev/null || true)
                if [[ -n "$data_dir" ]]; then
                    mkdir -p "$data_dir/Library/Caches"
                    cp "$_SCRIPT_CONFIG_FILE" "$data_dir/Library/Caches/scriptor-config.json"
                fi
            fi
            # IOS_LAUNCH_ARGS adds launch arguments of the project's own
            # (e.g. one that starts the app muted) to every simulator launch.
            local extra=()
            read -r -a extra <<< "${IOS_LAUNCH_ARGS:-}"
            # A script run starts a new process: one still running would
            # keep the environment of the run before.
            local fresh=()
            [[ "${_LAUNCH_FRESH:-false}" == "true" ]] && fresh=(--terminate-running-process)
            xcrun simctl launch ${fresh[@]+"${fresh[@]}"} "$SIM_ID" "$BUNDLE_ID" "$@" ${extra[@]+"${extra[@]}"} > /dev/null
            if [[ "${_QUIET_INSTALL:-${IOS_QUIET:-false}}" != "true" ]]; then
                _open_simulator_gui
            fi
            ;;
        iphoneos)
            [[ -z "${DEVICE_UDID:-}" ]] && { echo "✗ Device UDID unknown."; return 1; }
            _install_app || return 1
            # IOS_LAUNCH_ARGS reaches the phone too, and a running app is
            # started again so the arguments take effect.
            local extra=() args=()
            read -r -a extra <<< "${IOS_LAUNCH_ARGS:-}"
            args=("$@" ${extra[@]+"${extra[@]}"})
            local launch_status
            set +e
            if [[ ${#args[@]} -gt 0 ]]; then
                out=$(xcrun devicectl device process launch --terminate-existing --device "$DEVICE_UDID" "$BUNDLE_ID" -- "${args[@]}" 2>&1)
            else
                out=$(xcrun devicectl device process launch --device "$DEVICE_UDID" "$BUNDLE_ID" 2>&1)
            fi
            launch_status=$?
            set -e
            if [[ $launch_status -eq 0 ]] && echo "$out" | grep -q "Launched application"; then
                echo "✓ Launched"
            else
                echo "✗ Launch failed:"
                echo "$out" | tail -5
                return 1
            fi
            ;;
    esac
    _wait_for_app
}

# ── Unified redeploy ────────────────────────────────────────────────

_redeploy() {
    _terminate_app
    sleep "$REDEPLOY_GAP"
    if _do_build build; then
        _install_app || return 1
        _launch_app
    else
        return 1
    fi
}
