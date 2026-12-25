#!/usr/bin/env bash
# When startapp.sh runs Backblaze's installer, tested against stubs.
#
# The property that matters most: a container restarted before the account
# sign-in was finished runs the installer again, whatever the update settings
# say, and a signed-in client is only reinstalled for the reasons it was
# before: a newer version, or a different pinned one.
#
# Run:  bash tests/test-installer.sh
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
SRC="$HERE/../rootfs/startapp.sh"
FX="$(mktemp -d)"; trap 'rm -rf "$FX"' EXIT
BZ="$FX/wine/drive_c/ProgramData/Backblaze/bzdata"
FAILED=0
is(){ if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (got '$2', want '$3')"; FAILED=$((FAILED+1)); fi; }

# The stubs record each download, installer run and client launch. The archive
# holds the two programs the script looks for, and with SIGN_IN set the
# installer leaves the files a finished sign-in does. sleep ends the shell that
# calls it: start_app's, and the service watch it leaves in the background.
cat > "$FX/run.sh" <<'EOS'
log_message(){ echo "$*" >> "$log_file"; }
curl(){
    case "$*" in
        *--output*)    echo "$2" >> "$FX/fetched"; : > install_backblaze.exe ;;
        *http_code*)   printf 200 ;;
        *-I*)          echo "content-type: application/xml" ;;
        *)             echo '<update win32_version="10.0.4.1081" />' ;;
    esac
}
7z(){ : > "${3#-o}/bzdoinstall.exe"; : > "${3#-o}/bzbui.exe"; }
winepath(){ echo 'C:\bzextract'; }
wine(){
    case "$*" in
        *bzdoinstall.exe*)
            echo installer >> "$FX/calls"; echo "$1" > "$FX/through"
            [ -n "${SIGN_IN:-}" ] || return 1
            mkdir -p "$BZ/bzreports"
            echo '<bzinfo/>' > "$BZ/bzinfo.xml"
            echo "$SIGN_IN" > "$BZ/bzreports/bzserv_version.txt" ;;
        *bzbui.exe*) echo client >> "$FX/calls" ;;
    esac
}
sleep(){ [ "$1" = infinity ] && wait; exit 0; }
EOS
# The script's own paths, then everything from its error handler to the end.
{
    grep -E '^(local_version_file|account_file|install_exe_path)=' "$SRC"
    awk '/^# Function to handle errors/{on=1} on{print}' "$SRC"
} >> "$FX/run.sh"
grep -q '^fetch_and_install()' "$FX/run.sh" || { echo "FAIL could not find the install code in startapp.sh"; FAILED=$((FAILED+1)); }

start(){   # [VAR=value ...]: one container start on the folder as it stands; prints what ran
    rm -f "$FX/calls" "$FX/fetched" "$FX/log"; : > "$FX/log"
    env -i PATH="$PATH" FX="$FX" BZ="$BZ" WINEPREFIX="$FX/wine/" log_file="$FX/log" \
        FORCE_LATEST_UPDATE=true DISABLE_AUTOUPDATE=false BACKBLAZE_VERSION= "$@" bash "$FX/run.sh" >/dev/null 2>&1
    tr '\n' ' ' < "$FX/calls"
}
new_folder(){ rm -rf "$FX/wine"; mkdir -p "$FX/wine/drive_c" "$FX/wine/dosdevices"; ln -s ../drive_c "$FX/wine/dosdevices/c:"; }
signed_in(){ new_folder; start SIGN_IN="$1" >/dev/null; }   # with client version $1
again="running the installer again"

new_folder
is "a new folder: the installer, then the client" "$(start)" "installer client "
is "a new folder is not reported as an unfinished install" "$(grep -c "$again" "$FX/log")" 0
is "the installer runs through the program that redraws it" "$(cat "$FX/through")" /usr/local/lib/installer-redraw.exe

# That start left the program files in place and no account.
is "restarted before the sign-in: the installer again" "$(start)" "installer client "
is "and it is logged" "$(grep -c "$again" "$FX/log")" 1
is "and again, for as long as nobody signs in" "$(start)" "installer client "
is "with updates disabled" "$(start DISABLE_AUTOUPDATE=true)" "installer client "
is "with the update check off" "$(start FORCE_LATEST_UPDATE=false)" "installer client "
is "with a pinned client: once, not twice" "$(start BACKBLAZE_VERSION=10.0.1.1069)" "installer client "
is "and the pinned client is the one fetched" "$(grep -c 'bzinstall-win32-10.0.1.1069.exe' "$FX/fetched")" 1
is "signing in on that second try works" "$(start SIGN_IN=10.0.4.1081)" "installer client "
is "and the next start goes to the client" "$(start)" "client "

signed_in 10.0.4.1081
is "signed in and up to date: the client only" "$(start)" "client "
is "signed in, updates disabled: the client only" "$(start DISABLE_AUTOUPDATE=true)" "client "
is "signed in, update check off: the client only" "$(start FORCE_LATEST_UPDATE=false)" "client "
is "signed in, pinned to what is installed: the client only" "$(start BACKBLAZE_VERSION=10.0.4.1081)" "client "
is "signed in, pinned to another version: the installer" "$(start BACKBLAZE_VERSION=10.0.1.1069)" "installer client "

signed_in 10.0.1.1069
is "signed in, updates disabled, newer client out: the client only" "$(start DISABLE_AUTOUPDATE=true)" "client "
is "signed in, newer client out: the installer" "$(start)" "installer client "

# One of the two files on its own was a working install once, so it does not
# get a new sign-in.
signed_in 10.0.4.1081; rm "$BZ/bzreports/bzserv_version.txt"
is "an account but no version file: the client only" "$(start)" "client "
signed_in 10.0.4.1081; rm "$BZ/bzinfo.xml"
is "a version file but no account: the client only" "$(start)" "client "

# The service watch, with sleep standing in for the time that passes. It ends the
# watch after ten naps, and SIGN_IN_AT makes the account appear after that many.
{
    grep -E '^(local_version_file|account_file)=' "$SRC"
    awk '/^service_event\(\)/{on=1} /^start_app\(\)/{on=0} on{print}
         /^install_unfinished\(\)/{fn=1} fn{print} fn && /^}/{fn=0}' "$SRC"
    cat <<'EOS'
log_message(){ echo "$1" >> "$log_file"; }
bb_record(){ echo "$2" >> "$FX/recovery"; }
wine_bounded(){ echo "$2 $3 $4" >> "$FX/calls"; }
bzserv_running(){ return 1; }
naps=0
sleep(){
    naps=$((naps + 1)); [ "$naps" -le 10 ] || exit 0
    [ "$naps" != "${SIGN_IN_AT:-}" ] || echo '<bzinfo/>' > "$account_file"
}
watch_bzserv
EOS
} > "$FX/watch.sh"
watch(){   # [VAR=value]: ten naps of the watch; prints how often it started the service
    rm -f "$FX/calls" "$FX/recovery" "$FX/log"; touch "$FX/calls" "$FX/recovery" "$FX/log"
    env -i PATH="$PATH" FX="$FX" WINEPREFIX="$FX/wine/" log_file="$FX/log" "$@" bash "$FX/watch.sh" >/dev/null 2>&1
    grep -c '^net start' "$FX/calls"
}
new_folder; mkdir -p "$BZ/bzreports"
is "not signed in: the watch leaves the service alone" "$(watch)" 0
is "and records no failures" "$(grep -c . "$FX/recovery")" 0
is "and says why once" "$(grep -c 'not signed in yet' "$FX/log")" 1
is "signed in later: the watch starts the service" "$([ "$(watch SIGN_IN_AT=3)" -gt 0 ] && echo yes)" yes
is "signed in from the start: the watch starts the service" "$([ "$(watch)" -gt 0 ] && echo yes)" yes
is "and records it" "$(grep -c 'starting it' "$FX/recovery" | sed 's/[1-9][0-9]*/some/')" some
rm "$BZ/bzinfo.xml"; echo 10.0.1.1069 > "$BZ/bzreports/bzserv_version.txt"
is "a version file but no account: the watch starts the service" "$([ "$(watch)" -gt 0 ] && echo yes)" yes

echo "$FAILED failures"
exit $(( FAILED > 0 ? 1 : 0 ))
