#!/bin/bash
set -x

# Define globals
local_version_file="${WINEPREFIX}dosdevices/c:/ProgramData/Backblaze/bzdata/bzreports/bzserv_version.txt"
account_file="${WINEPREFIX}dosdevices/c:/ProgramData/Backblaze/bzdata/bzinfo.xml"
install_exe_path="${WINEPREFIX}dosdevices/c:/"
log_file="${STARTUP_LOGFILE:-${WINEPREFIX}dosdevices/c:/backblaze-wine-startapp.log}"
# There once the client has been launched. Until somebody signs in, that is how the
# web pages tell a closed installer from one still being downloaded. /tmp outlives
# a restart of the container, so an old one is removed first.
client_launched="/tmp/.bb-client-launched"
# Left by the web page to ask for the installer again (bbinstaller.py). It holds
# nothing: only that it is there counts.
installer_request="/tmp/.bb-installer-request"
rm -f "$client_launched" "$installer_request"

export WINEARCH="win64"
export WINEDLLOVERRIDES="mscoree=" # Disable Mono installation

log_message() {
    # The log file lives inside the Wine prefix, which does not exist on the very
    # first run. Skip logging until its directory exists - a trailing 2>/dev/null
    # does NOT suppress the error, because bash reports the failed >> redirection
    # before it applies the stderr redirect.
    [ -d "$(dirname "$log_file")" ] || return 0
    echo "$(date): $1" >> "$log_file" 2>/dev/null
}

# --- Wine prefix preparation -------------------------------------------------
# Backblaze 10.x is a native 64-bit application that refuses to install on
# anything older than Windows 10. The prefix MUST be win64 and MUST
# report Windows 10. Getting the OS version right fixes the installer's
# "unsupported operating system / Windows XP" error.

# A leftover 32-bit prefix (from the pre-10.x era) can never run the 64-bit
# client, so remove it and let it be rebuilt as win64.
if [ -f "${WINEPREFIX}system.reg" ] && grep -q '#arch=win32' "${WINEPREFIX}system.reg" 2>/dev/null; then
    echo "WINE: legacy 32-bit prefix detected - removing so it is rebuilt as win64"
    log_message "WINE: removed legacy 32-bit prefix"
    rm -rf "${WINEPREFIX}"
fi

# Initialise the prefix on first run.
if [ ! -f "${WINEPREFIX}system.reg" ]; then
    echo "WINE: no prefix found - initialising a fresh win64 prefix"
    log_message "WINE: initialising fresh win64 prefix"
    wineboot -i
    wineserver -w
fi

# Map the host backup drives (/drive_d .. /drive_y) to Wine drive letters by
# creating dosdevices symlinks. This MUST happen here - before the first Wine
# command that starts the long-lived wineserver (force_windows_10 below). Wine
# only enumerates its drives when the server starts, so a symlink created later
# (as this used to be, right before launching Backblaze) is invisible until the
# *next* container start. That is why a newly added drive only appeared
# after a restart. Creating the links now, while no server is running, makes the
# drive available on the very first launch. (Trailing slash on the target is
# irrelevant to Wine. Both /drive_x and /drive_x/ work.)
for x in {d..z}; do
    if test -d "/drive_${x}" && ! test -d "${WINEPREFIX}dosdevices/${x}:"; then
        log_message "DRIVE: drive_${x} found - linking to Wine drive ${x}:"
        ln -s "/drive_${x}/" "${WINEPREFIX}dosdevices/${x}:"
    fi
done
# A prefix has z: -> / from the moment Wine creates it, so the loop above leaves
# Z: alone. It stays that way: Wine needs a drive letter that covers the
# container's own files, such as the program that runs the installer.
if test -d "/drive_z" && ! test "${WINEPREFIX}dosdevices/z:" -ef "/drive_z"; then
    log_message "DRIVE: /drive_z is not mapped, because Wine uses Z: for the container's own files. Mount that folder as one of /drive_d to /drive_y instead"
fi

# Say which drives are protected from everything in this container, and which
# ones the client will refuse because it has nowhere to write on them. A drive
# mounted read-only needs its .bzvol folder mounted again on top of it.
if [ -r /usr/local/lib/bb-drive-access.sh ]; then
    . /usr/local/lib/bb-drive-access.sh
    for x in {d..y}; do
        test -d "/drive_${x}" || continue
        _da_letter="$(printf '%s' "$x" | tr 'a-z' 'A-Z')"
        # Traced, the check would add a dozen lines to the log for each drive.
        case "$({ set +x; } 2>/dev/null; bb_drive_access "/drive_${x}")" in
            protected)
                log_message "DRIVE: ${_da_letter}: is mounted read-only, with a .bzvol folder that Backblaze can write to" ;;
            read-only)
                log_message "DRIVE: ${_da_letter}: is read-only and has no .bzvol folder that Backblaze can write to, which it needs to back the drive up. Mount that folder too: -v <host folder>/.bzvol:/drive_${x}/.bzvol" ;;
            denied)
                log_message "DRIVE: ${_da_letter}: user $(id -u) cannot write to /drive_${x}/.bzvol, which Backblaze needs to back the drive up. Run bb-doctor for the repair" ;;
        esac
    done
fi

# Which drives show their mount points (ZFS datasets) as plain folders, so the
# client backs up what is inside them. The fork's Wine (the beta and
# :latest-patched) reads WINE_MOUNTPOINTS_AS_DIRS once per process and every
# Wine process inherits it, so it is exported here, before the first Wine
# command below starts the server and the services. WineHQ's Wine has no such
# patch, so on :latest the setting is logged and left out.
if [ -r /usr/local/lib/bb-mountpoints.sh ]; then
    . /usr/local/lib/bb-mountpoints.sh
    _mp_value="$(bb_mountpoints_value)"
    if bb_mountpoints_ignored; then
        log_message "DRIVE: MOUNTPOINTS_AS_DIRS=${MOUNTPOINTS_AS_DIRS} is not understood, so it is left off. Use all, off or drive letters such as d,e"
    fi
    if [ -n "$_mp_value" ] && [ -r /usr/local/lib/bb-wine-switches.sh ] \
       && [ "$(. /usr/local/lib/bb-wine-switches.sh; bb_ws_state WINE_MOUNTPOINTS_AS_DIRS)" = absent ]; then
        log_message "DRIVE: datasets as folders is set, but this Wine has no such patch (it needs latest-patched or the beta)"
        _mp_value=""
    fi
    if [ -n "$_mp_value" ]; then
        export WINE_MOUNTPOINTS_AS_DIRS="$_mp_value"
        log_message "DRIVE: mount points shown as folders on: $([ "$_mp_value" = 1 ] && echo 'every drive' || echo "$_mp_value" | tr 'a-z' 'A-Z')"
    else
        unset WINE_MOUNTPOINTS_AS_DIRS
    fi
    printf '%s\n' "$_mp_value" > /tmp/.bb-mountpoints-applied 2>/dev/null || true
fi

# The fork's Wine (the beta and :latest-patched) has a runtime switch for each
# of its patches; WineHQ's Wine has none and this does nothing. Wine reads each
# switch when a process starts and wineserver when it starts, so they are
# exported here, before the first Wine command below. A switch that needs
# another one that is off is turned off with it. With the service token off,
# a client from 10.0.3.1075 on completes no backup pass, so an unpinned client
# is pinned to the last release that works without it.
if [ -r /usr/local/lib/bb-wine-switches.sh ]; then
    . /usr/local/lib/bb-wine-switches.sh
    # Which Wine this is, and the newest that has run the prefix. Moving to an
    # older one (from the beta or :latest-patched back to :latest) is logged
    # here and reported by bb-doctor; the record keeps the newer version.
    _ws_now="$(wine --version 2>/dev/null | head -1)"
    _ws_high="$(head -1 "$BB_WS_WINE_HIGH" 2>/dev/null)"
    printf '%s\n' "$_ws_now" > "$BB_WS_WINE_NOW" 2>/dev/null || true
    if [ -n "$_ws_now" ]; then
        if [ -n "$_ws_high" ] && bb_ws_wine_older "$_ws_now" "$_ws_high"; then
            log_message "WINE: this prefix was last updated by ${_ws_high}, newer than this ${_ws_now}"
        else
            printf '%s\n' "$_ws_now" > "$BB_WS_WINE_HIGH" 2>/dev/null || true
        fi
    fi
    : > "$BB_WS_APPLIED" 2>/dev/null || true
    bb_ws_resolve | while read -r _ws_var _ws_val _ws_note; do
        printf '%s=%s\n' "$_ws_var" "$_ws_val" >> "$BB_WS_APPLIED" 2>/dev/null || true
        [ -n "$_ws_note" ] && log_message "WINE: ${_ws_var} ${_ws_note}"
    done
    while IFS='=' read -r _ws_var _ws_val; do
        [ -n "$_ws_var" ] || continue
        export "${_ws_var}=${_ws_val}"
    done < "$BB_WS_APPLIED"
    log_message "WINE: switches $(tr '\n' ' ' < "$BB_WS_APPLIED" 2>/dev/null)"
    if bb_ws_token_off; then
        if [ -z "${BACKBLAZE_VERSION:-}" ]; then
            export BACKBLAZE_VERSION="$BB_WS_SAFE_CLIENT"
            log_message "WINE: service token is off, so the client is pinned to ${BB_WS_SAFE_CLIENT}"
        elif bb_ws_client_needs_token "$BACKBLAZE_VERSION"; then
            log_message "WINE: service token is off but BACKBLAZE_VERSION=${BACKBLAZE_VERSION} needs it; backup passes will not complete"
        fi
    fi
fi

# Force the reported Windows version to Windows 10 on EVERY start. We set both
# Wine's version key (the one winecfg writes) and the raw NT
# CurrentVersion keys, so the check passes no matter how Backblaze probes the OS.
force_windows_10() {
    wine reg add 'HKCU\Software\Wine' /v Version /t REG_SZ /d win10 /f
    nt_key='HKLM\Software\Microsoft\Windows NT\CurrentVersion'
    wine reg add "$nt_key" /v CurrentVersion            /t REG_SZ    /d '10.0'  /f
    wine reg add "$nt_key" /v CurrentBuild              /t REG_SZ    /d '19045' /f
    wine reg add "$nt_key" /v CurrentBuildNumber        /t REG_SZ    /d '19045' /f
    wine reg add "$nt_key" /v ProductName               /t REG_SZ    /d 'Microsoft Windows 10' /f
    wine reg add "$nt_key" /v CurrentMajorVersionNumber /t REG_DWORD /d 10 /f
    wine reg add "$nt_key" /v CurrentMinorVersionNumber /t REG_DWORD /d 0  /f
    # Defeat the Windows 8.1+ GetVersionEx "version lie": an *unmanifested* process
    # is told 6.2 (Windows 8) regardless of the keys set above. Telling Wine to
    # prefer an external manifest lets the rundll32.exe.manifest written by
    # install_supportedos_manifest() declare a Windows 10/11 supportedOS, so the
    # .NET "CheckVersions" action Backblaze runs inside rundll32 sees the real 10.0.
    wine reg add 'HKLM\Software\Microsoft\Windows\CurrentVersion\SideBySide' /v PreferExternalManifest /t REG_DWORD /d 1 /f
    # Do NOT "wineserver -w" here. reg writes are synchronous, and once Backblaze
    # is installed the first wine call auto-starts its persistent bzserv service -
    # waiting for the server to terminate would then block forever and the GUI
    # (bzbui.exe) would never launch.
}

# Backblaze runs a .NET MSI custom action ("CheckVersions") inside rundll32.exe -
# during a normal MSI install and during its in-app
# self-update. Thanks to the Windows 8.1+ "version lie", that unmanifested
# rundll32 is told Windows 8 (6.2) and the action aborts with "MajorVerTooOld" /
# "unsupported OS", even though force_windows_10() set the prefix to 10.0. We drop
# an external manifest declaring a Windows 10/11 supportedOS into both system
# dirs. With the PreferExternalManifest key set in force_windows_10(),
# GetVersionEx then returns the real 10.0. Our installer bypasses the MSI so this
# is not needed for the first install, but it keeps Backblaze's self-update from
# breaking on the OS gate once it ships a version newer than the installed one.
# (Mirrors upstream's assets/rundll32.exe.manifest, written at runtime so the fix
# stays self-contained in this script instead of a baked image template.)
install_supportedos_manifest() {
    for d in system32 syswow64; do
        dir="${WINEPREFIX}drive_c/windows/${d}"
        [ -d "$dir" ] || continue
        cat > "$dir/rundll32.exe.manifest" <<'EOF'
<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0">
  <compatibility xmlns="urn:schemas-microsoft-com:compatibility.v1">
    <application>
      <!-- Windows 10/11 -->
      <supportedOS Id="{8e0f7a12-bfb3-4fe8-b9a5-48fd50a15a9a}"/>
      <!-- Windows 8.1 -->
      <supportedOS Id="{1f676c76-80e1-4239-95bb-83d0f6d0da78}"/>
      <!-- Windows 8 -->
      <supportedOS Id="{4a2f28e3-53b9-4441-ba9c-d69d4a4a6e38}"/>
    </application>
  </compatibility>
</assembly>
EOF
        log_message "WINE: installed rundll32 supportedOS manifest into ${d}"
    done
}

echo "WINE: binary=$(command -v wine) version=$(wine --version 2>/dev/null)"
echo "WINE: WINEARCH=${WINEARCH} WINEPREFIX=${WINEPREFIX}"
echo "WINE: forcing reported Windows version to Windows 10"
force_windows_10
install_supportedos_manifest
echo "WINE: OS version now reported by the prefix:"
wine cmd /c ver 2>/dev/null | tr -d '\r'
log_message "WINE: prefix ready and reporting Windows 10"

# Set the Wine "virtual desktop" by writing the registry directly. We must NOT
# use "winetricks vd=..." here: winetricks runs "wineserver -w" internally, which
# hangs forever once Backblaze's persistent bzserv service is running (it never
# lets the wineserver terminate). These are the keys winetricks writes.
cd "$WINEPREFIX"
explorer_key='HKCU\Software\Wine\Explorer'
desktops_key='HKCU\Software\Wine\Explorer\Desktops'
if [ "$DISABLE_VIRTUAL_DESKTOP" = "true" ]; then
    log_message "WINE: DISABLE_VIRTUAL_DESKTOP=true - disabling Virtual Desktop mode"
    wine reg delete "$explorer_key" /v Desktop /f 2>/dev/null
    wine reg delete "$desktops_key" /v Default /f 2>/dev/null
else
    desktop_size="${DISPLAY_WIDTH:-900}x${DISPLAY_HEIGHT:-700}"
    log_message "WINE: Enabling Virtual Desktop mode at $desktop_size"
    wine reg add "$explorer_key" /v Desktop /t REG_SZ /d Default /f
    wine reg add "$desktops_key" /v Default /t REG_SZ /d "$desktop_size" /f
fi

# Disclaimer
    # Check if auto-updates are disabled
if [ "$DISABLE_AUTOUPDATE" = "true" ]; then
    echo "Auto-updates are disabled. Backblaze won't be updated."
else
    # Check the status of FORCE_LATEST_UPDATE
    if [ "$FORCE_LATEST_UPDATE" = "true" ]; then
        echo "FORCE_LATEST_UPDATE is enabled which may brick your installation."
    else
        echo "FORCE_LATEST_UPDATE is disabled. Keeping the installed version without checking for updates."
    fi
fi

# Function to handle errors
handle_error() {
    echo "Error: $1" >> "$log_file"
    start_app # Start app even if there is a problem with the updater
}

# A download that stalls is given up after a minute, so it cannot hold up
# start-up for ever. There is no limit on the whole download, because a slow
# line may need a long time.
bounded_curl() {
    curl "$@" --connect-timeout 20 --speed-limit 1024 --speed-time 60
}

# Without a client there is nothing to start, so fetch_and_install returns and
# the first install tries again. With one, it is started as it is.
install_failed() {
    if client_usable; then
        handle_error "$1"
    else
        log_message "Error: $1"
    fi
}

# Returns 1 if it could not install the client and there is none to start.
fetch_and_install() {
    cd "$install_exe_path" || { install_failed "INSTALLER: can't navigate to $install_exe_path"; return 1; }
    log_message "INSTALLER: downloading the latest Backblaze installer"
    # a pinned BACKBLAZE_VERSION comes from Backblaze's versioned URL,
    # the newest client otherwise.
    installer_url="https://www.backblaze.com/win32/install_backblaze.exe"
    if [ -n "${BACKBLAZE_VERSION:-}" ]; then
        installer_url="https://secure.backblaze.com/api/install_backblaze?file=bzinstall-win32-${BACKBLAZE_VERSION}.exe"
        log_message "INSTALLER: BACKBLAZE_VERSION=${BACKBLAZE_VERSION}, fetching that installer"
    fi
    http_code="$(bounded_curl -fL "$installer_url" --output "install_backblaze.exe" -w '%{http_code}')"
    curl_exit=$?
    if [ "$curl_exit" -ne 0 ]; then
        [ "$http_code" = 404 ] && log_no_such_version
        install_failed "INSTALLER: failed to download installer (curl exit code $curl_exit, HTTP status ${http_code:-none})"
        return 1
    fi
    # Backblaze 10.x ships an MSI whose WiX OS-version action rejects Wine
    # (GetVersionEx reports Windows 8 to unmanifested processes, and there is no
    # way to manifest the builtin msiexec). The installer is just a CAB wrapper,
    # so we bypass the MSI: extract the payload and drive Backblaze's native
    # installer (bzdoinstall.exe) directly - its only OS gate rejects *server*
    # editions, which a normal win64 workstation prefix passes.
    log_message "INSTALLER: extracting installer payload"
    extract_dir="${install_exe_path}bzextract"
    rm -rf "$extract_dir"
    mkdir -p "$extract_dir"
    7z x -y -o"$extract_dir" "install_backblaze.exe" >/dev/null 2>&1
    find "$extract_dir" -type f -iname '*.cab' -exec 7z x -y -o"$extract_dir" {} \; >/dev/null 2>&1

    src_dir="$(dirname "$(find "$extract_dir" -iname 'bzdoinstall.exe' | head -1)")"
    if [ ! -f "$src_dir/bzdoinstall.exe" ]; then
        # Backblaze answers for a version it does not have with a web page, not
        # a 404, so the file is what shows it. A Windows program starts with MZ.
        [ "$(head -c 2 install_backblaze.exe | tr -d '\0')" = MZ ] || log_no_such_version
        install_failed "INSTALLER: bzdoinstall.exe not found after extracting install_backblaze.exe"
        return 1
    fi

    # A run asked for from the web page is only for a client nobody has signed in
    # to, and the download took a while.
    if [ -n "${app_started:-}" ] && ! install_unfinished; then
        log_message "INSTALLER: the client has been signed in since, so it is left as it is"
        return 1
    fi

    # Place the program files into the install directory. bzdoinstall.exe does
    # NOT copy them itself - in the normal flow the MSI does this first - so we
    # perform that step, otherwise service registration fails with "not on disk".
    bb_dir="${WINEPREFIX}drive_c/Program Files/Backblaze"
    mkdir -p "$bb_dir"
    cp "$src_dir"/bz*.exe "$src_dir"/*.dll "$src_dir"/*.xml "$src_dir"/*.gif "$src_dir"/*.ico "$src_dir"/*.txt "$bb_dir/" 2>/dev/null

    # Run the native installer. On a first install this shows Backblaze's account
    # sign-in in the GUI (sign in via the web UI). On later runs it detects the
    # existing account and finalises (registers and starts bzserv).
    log_message "INSTALLER: launching bzdoinstall.exe"
    cd "$src_dir" || { install_failed "INSTALLER: can't navigate to $src_dir"; return 1; }
    # Through installer-redraw.exe, which has it draw its first screen again after
    # Wine has wiped it (build/installer-redraw.c), and returns its exit code.
    wine /usr/local/lib/installer-redraw.exe bzdoinstall.exe -doinstall "$(winepath -w "$src_dir")"
    install_exit=$?
    log_message "INSTALLER: bzdoinstall.exe exited with code $install_exit"
    # A request made while this was still downloading has had its answer.
    rm -f "$installer_request"
    if [ ! -f "$bb_dir/bzbui.exe" ]; then
        install_failed "INSTALLER: bzbui.exe missing after install (bzdoinstall exit code: $install_exit)"
        return 1
    fi
    return 0
}

log_no_such_version() {
    if [ -n "${BACKBLAZE_VERSION:-}" ]; then
        log_message "INSTALLER: Backblaze sent no installer for BACKBLAZE_VERSION=${BACKBLAZE_VERSION}. Check that the version number exists"
    else
        log_message "INSTALLER: Backblaze's download address did not return an installer"
    fi
}

# Backblaze's bzbui.exe references its high-DPI skin assets with hyphenated names
# (e.g. "bzbui_skin_bg-4x.gif", "windows-computer-4x_dm.gif"), but the installer
# payload ships them with underscores ("bzbui_skin_bg_4x.gif"). Without the
# hyphen-named copies bzbui cannot build its main control-panel window - it
# renders unstyled and logs "could not CreateDialog for main white window". The
# naming differs across asset families (some flip every "_", some only the one
# before "4x"), so we read the exact names the binaries reference and alias
# each from its underscore twin. The wanted name with every "-" turned back
# into "_" is the file already on disk. Deriving the list from the binaries
# keeps it complete across client versions, so the GUI renders correctly on
# the first launch.
create_skin_aliases() {
    bb_dir="${WINEPREFIX}drive_c/Program Files/Backblaze"
    [ -d "$bb_dir" ] || return 0
    grep -aohE '[A-Za-z0-9_-]+-4x[A-Za-z0-9_]*\.gif' "$bb_dir"/*.exe "$bb_dir"/*.dll 2>/dev/null \
        | sort -u | while read -r want; do
            have="$(printf '%s' "$want" | tr '-' '_')"
            [ -f "$bb_dir/$have" ] && [ ! -e "$bb_dir/$want" ] && cp -- "$bb_dir/$have" "$bb_dir/$want"
        done
}

# Backblaze's service, bzserv, is the process that runs backup passes. Wine's
# service manager starts it when the prefix boots, but that start
# can fail without a trace: on 2026-09-19 bzserv died 60 ms in, during the
# prefix update that follows a Wine version change, and nothing restarted it.
# The GUI does not start the service under Wine, so the container sat with a
# healthy-looking GUI and no backup for half an hour. This checks once the
# GUI has had time to settle and starts the service if it is not running.
# One retry a minute later covers a slow boot. After the boot check it keeps
# watching every five minutes, because bzserv can also die later: on
# 2026-09-20 it exited with code 1067 six hours into a run and nothing
# brought it back. Each start is logged, and a service that will not stay up
# produces one attempt per cycle rather than a tight loop.
# The check reads the process table. On 2026-09-23 Wine's service
# manager reported bzserv RUNNING for an hour after the process had gone, so
# this check said fine while bb-health said DOWN, and the start below did
# nothing because a start on a service the manager thinks is running is a
# no-op. bb-health and bb-doctor look at the process table for the same reason.
. /usr/local/lib/bb-record.sh 2>/dev/null || bb_record() { :; }
service_event() { log_message "SERVICE: $1"; bb_record service "$1"; }

bzserv_running() {
    for _c in /proc/[0-9]*/cmdline; do
        [ -r "$_c" ] || continue
        tr '\0' ' ' < "$_c" 2>/dev/null | grep -q 'bzserv.exe' && return 0
    done
    return 1
}

# A Wine helper can hang on start-up (a "sc query" sat for 53 minutes on
# 2026-09-24 and stalled the watch behind it), so every call here is bounded
# and a hung one is killed with the processes it started.
wine_bounded() {
    timeout -k 10 "$1" setsid wine "$2" "$3" "$4" 2>/dev/null
}

# Stop, then start. The stop clears the record the service manager keeps
# when the process has died under it, which otherwise makes the start a
# no-op. On a service that is already stopped it fails harmlessly. Two Wine
# launches instead of three: the query that used to decide whether to stop
# is the one helper that hung for 53 minutes, and this path only runs once
# the process table has already said the service is gone. Output is
# discarded. bzserv_running checks the result afterwards, and the service
# log has the detail.
bzserv_start() {
    wine_bounded 60 net stop bzserv >/dev/null
    sleep 3
    wine_bounded 120 net start bzserv >/dev/null
}

ensure_bzserv() {
    tries=0
    while [ "$tries" -lt 2 ]; do
        sleep 60
        bzserv_running && { [ "$tries" -eq 0 ] || service_event "bzserv is running now"; return 0; }
        tries=$((tries + 1))
        service_event "bzserv is not running - starting it (attempt ${tries})"
        bzserv_start
    done
    sleep 30
    if bzserv_running; then
        service_event "bzserv is running now"
    else
        service_event "bzserv did not start - no backup passes will run; see bzlogs/bzserv"
    fi
}

# Before the first sign-in there is no service to start, so the watch waits for
# one. Trying anyway put a failure in the logs every five minutes for ever.
# The account can be on the disk while the installer still works. One that the web
# page asked for runs beside this watch, so its end is waited for as well: the
# installer sets the service up, and starting it here would get in its way.
watch_bzserv() {
    if install_unfinished; then
        log_message "SERVICE: the client is not signed in yet - bzserv is started once it is"
        while install_unfinished || [ -n "$(program_pids bzdoinstall.exe)" ]; do sleep 60; done
    fi
    ensure_bzserv
    while true; do
        sleep 300
        bzserv_running && continue
        service_event "bzserv has stopped - starting it again"
        bzserv_start
        sleep 60
        if bzserv_running; then
            service_event "bzserv is running now"
        else
            service_event "bzserv did not start - will try again in five minutes; see bzlogs/bzserv"
        fi
    done
}

# The processes that run the program $1, by the first word of their command line,
# which Wine writes as a Unix path or a Windows one. Others only name it among
# their arguments: installer-redraw.exe, and the find and grep in here.
# Always run as $(program_pids x), so only that is left out of the trace.
program_pids() {
    { set +x; } 2>/dev/null
    for _c in /proc/[0-9]*/cmdline; do
        _p=""
        { IFS= read -r -d '' _p < "$_c"; } 2>/dev/null
        _p="${_p##*/}"
        [ "${_p##*\\}" = "$1" ] || continue
        _c="${_c%/cmdline}"
        echo "${_c##*/}"
    done
}

# Stops bzbui.exe and nothing else. The service, bzserv, and wineserver stay up.
# Returns 1 if it is still there after fifteen seconds.
stop_client() {
    for _try in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
        _pids="$(program_pids bzbui.exe)"
        [ -n "$_pids" ] || return 0
        case "$_try" in
            1)  kill $_pids 2>/dev/null ;;
            11) kill -9 $_pids 2>/dev/null ;;
        esac
        sleep 1
    done
    [ -z "$(program_pids bzbui.exe)" ]
}

launch_client() {
    create_skin_aliases
    log_message "STARTAPP: Starting Backblaze version $(cat "$local_version_file")"
    wine "${WINEPREFIX}drive_c/Program Files/Backblaze/bzbui.exe" -noquiet &
    # set -C makes a new file and never writes through a link.
    ( set -C; : > "$client_launched" ) 2>/dev/null
}

# The first call starts the client, the service watch and the loop that waits for
# requests, and never returns, because the container stops when this script ends.
# The loop runs in the background for the same reason: bash ends a script that
# cannot start a process, and that must not stop the container and its backup.
# handle_error calls this too, also from an install that the loop runs later. All
# of it is there by then, so that call does nothing and the loop carries on.
start_app() {
    [ -z "${app_started:-}" ] || return 0
    app_started=1
    launch_client
    watch_bzserv &
    serve_requests &
    sleep infinity
}

# Takes the page's request, if there is one. Only a plain file of this user's
# counts, and a link is removed without a look at what it points to. One that
# cannot be removed is not acted on, or it would be acted on for ever.
take_request() {
    [ -e "$installer_request" ] || [ -L "$installer_request" ] || return 1
    _ours=0
    [ -f "$installer_request" ] && [ ! -L "$installer_request" ] && [ -O "$installer_request" ] && _ours=1
    rm -f "$installer_request" 2>/dev/null || return 1
    [ "$_ours" = 1 ]
}

# Waits five seconds without starting a process, because the first loop below does
# it for as long as the container runs. It reads from a pipe that this shell holds open
# at both ends, so nothing ever comes and it never closes. The pipe is made once.
# If that fails, sleep does the waiting. Returns more than 0 only if that failed too.
nap() {
    [ -n "${_pipe:-}" ] || { exec {_pipe}<> <(:); } 2>/dev/null
    read -r -t 5 -u "${_pipe:-}" 2>/dev/null
    [ $? -gt 128 ] || sleep 5
}

# The script is traced into the container log, which these two loops would fill,
# so the trace is off while they wait. This one ends if it cannot wait, rather than
# go round without a pause.
serve_requests() {
    { set +x; } 2>/dev/null
    while nap; do
        if take_request; then
            set -x
            run_installer_again
            { set +x; } 2>/dev/null
        fi
    done
}

# Waits $1 seconds before the next try, or until the page asks for it.
wait_for_retry() {
    { set +x; } 2>/dev/null
    _left="$1"
    while [ "$_left" -gt 0 ]; do
        if take_request; then
            log_message "INSTALLER: asked from the web page to try again now"
            break
        fi
        nap
        _left=$((_left - 5))
    done
    set -x
}

# For a client whose installer was closed before the sign-in. A signed-in client
# is never touched. The page has looked already, but that was a moment ago, so
# all of it is looked at again here.
run_installer_again() {
    if ! install_unfinished; then
        log_message "INSTALLER: asked to run again, but the client is signed in, so nothing was done"
        return
    fi
    if [ -n "$(program_pids bzdoinstall.exe)" ]; then
        log_message "INSTALLER: asked to run again, but it is already open, so nothing was done"
        return
    fi
    log_message "INSTALLER: asked from the web page to run again"
    rm -f "$client_launched"
    if stop_client; then
        fetch_and_install || ! install_unfinished ||
            log_message "INSTALLER: the installer did not run. Ask for it again on the Tools tab, or restart the container"
        launch_client
    else
        # A second client beside it would only add to the trouble.
        log_message "INSTALLER: the Backblaze window did not close, so the installer was not run. Restart the container"
        ( set -C; : > "$client_launched" ) 2>/dev/null
    fi
}

# Whether the last install stopped before the account sign-in was finished.
# fetch_and_install puts the program files in place before bzdoinstall.exe
# asks for the account, so bzbui.exe is there either way. A finished install
# also has bzinfo.xml, which holds the account, and a version file. With
# neither, the client opens a control panel without an account and never asks
# for one. Both have to be missing: if only one is, this was a working install,
# and it is left alone.
install_unfinished() {
    [ ! -e "$account_file" ] && [ ! -e "$local_version_file" ]
}

client_usable() {
    [ -f "${WINEPREFIX}drive_c/Program Files/Backblaze/bzbui.exe" ] && ! install_unfinished
}

if client_usable; then
    check_url_validity() {
        url="$1"
        if http_code=$(bounded_curl -s -o /dev/null -w "%{http_code}" "$url"); then
            if [ "$http_code" -eq 200 ]; then
                content_type=$(bounded_curl -s -I "$url" | grep -i content-type | cut -d ':' -f2)
                if echo "$content_type" | grep -q "xml"; then
                    return 0 # Valid XML content found
                fi
            fi
        fi
        return 1 # Invalid or unavailable content
    }

    compare_versions() {
        local_version="$1"
        compare_version="$2"

        if dpkg --compare-versions "$local_version" lt "$compare_version"; then
            return 0 # The compare_version is higher
        else
            return 1 # The local version is higher or equal
        fi
    }



    # A pinned client version comes first: it wins over DISABLE_AUTOUPDATE, which
    # then means only "do not look for a newer client", and over the update
    # check below. Installed on every start that finds a different version,
    # downwards included: 10.0.3.1075 loses its four-hour lock under Wine, and
    # the way back is 10.0.1.1069 over it. Putting it after the DISABLE check
    # made the pin inert for everyone who had followed the advice to disable
    # updates, and those were the users who needed it. Direction does not
    # matter to fetch_and_install: bzdoinstall.exe never copies the program files (the MSI does, on Windows), the cp above it does,
    # and cp has no opinion about versions.
    if [ -n "${BACKBLAZE_VERSION:-}" ]; then
        local_version=$(cat "$local_version_file" 2>/dev/null)
        if [ "$local_version" = "$BACKBLAZE_VERSION" ]; then
            log_message "UPDATER: BACKBLAZE_VERSION=${BACKBLAZE_VERSION} is installed - not reinstalling"
        else
            log_message "UPDATER: BACKBLAZE_VERSION=${BACKBLAZE_VERSION} pinned, installed ${local_version:-unknown} - installing the pinned version"
            fetch_and_install
        fi
        start_app
    fi

    # Check if auto-updates are disabled
    if [ "$DISABLE_AUTOUPDATE" = "true" ]; then
        log_message "UPDATER: DISABLE_AUTOUPDATE=true, Auto-updates are disabled. Starting Backblaze without updating."
        start_app
    fi

    # Update process for force_latest_update set to true or not set
    if [ "$FORCE_LATEST_UPDATE" = "true" ]; then
        # Main auto update logic
        if [ -f "$local_version_file" ]; then
            log_message "UPDATER: FORCE_LATEST_UPDATE=true, checking for a new version"
            urls="
                https://ca000.backblaze.com/api/clientversion.xml
                https://ca001.backblaze.com/api/clientversion.xml
                https://ca002.backblaze.com/api/clientversion.xml
                https://ca003.backblaze.com/api/clientversion.xml
                https://ca004.backblaze.com/api/clientversion.xml
                https://ca005.backblaze.com/api/clientversion.xml
            "

            for url in $urls; do
                if check_url_validity "$url"; then
                    xml_content=$(bounded_curl -s "$url") || handle_error "UPDATER: Failed to fetch XML content"
                    xml_version=$(echo "$xml_content" | grep -o '<update win32_version="[0-9.]*"' | cut -d'"' -f2)
                    local_version=$(cat "$local_version_file") || handle_error "UPDATER: Failed to read local version from $local_version_file"
                    log_message "UPDATER: Installed Version=$local_version"
                    log_message "UPDATER: Latest Version=$xml_version"
                    if [ -n "$local_version" ] && [ -n "$xml_version" ] && compare_versions "$local_version" "$xml_version"; then
                        log_message "UPDATER: Newer version $xml_version found (installed $local_version) - downloading and installing"
                        fetch_and_install
                        start_app # Exit after successful download+installation and start app
                    else
                        log_message "UPDATER: Installed version ($local_version) is up to date - not reinstalling"
                        start_app # Exit autoupdate and start app
                    fi
                fi
            done

            handle_error "No valid XML content found or all URLs are unavailable."
        else
            handle_error "Local version file not found. Exiting."
        fi
    else
        # FORCE_LATEST_UPDATE=false: keep the installed client, skip the update check.
        log_message "UPDATER: FORCE_LATEST_UPDATE=false, keeping the installed version without checking for updates"
        start_app
    fi
else # Client not installed, or its sign-in never finished
    [ -f "${WINEPREFIX}drive_c/Program Files/Backblaze/bzbui.exe" ] &&
        log_message "INSTALLER: the last install stopped before the sign-in was finished - running the installer again"
    # There is no client to fall back on, so keep trying. Exiting instead would
    # stop a container that has no restart policy for good.
    retry_delay=30
    until fetch_and_install; do
        log_message "INSTALLER: Backblaze is not installed - trying again in ${retry_delay} seconds"
        wait_for_retry "$retry_delay"
        retry_delay=$((retry_delay * 2))
        [ "$retry_delay" -gt 300 ] && retry_delay=300
    done
    start_app
fi
