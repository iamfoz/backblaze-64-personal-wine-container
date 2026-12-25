#!/usr/bin/env bash
# When startapp.sh runs Backblaze's installer, tested against stubs.
#
# The property that matters most: a container restarted before the account
# sign-in was finished runs the installer again, whatever the update settings
# say, and a signed-in client is only reinstalled for the reasons it was
# before: a newer version, or a different pinned one. A first install that
# cannot download the client keeps trying, and an update that cannot starts the
# client that is there.
#
# Run:  bash tests/test-installer.sh
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
SRC="$HERE/../rootfs/startapp.sh"
# Without this the paths below would start at /, so stop here if it is not made.
FX="$(mktemp -d)" && [ -d "$FX" ] || { echo "cannot make a temporary folder" >&2; exit 1; }
stop_started(){ [ ! -f "$FX/started" ] || while read -r pid _; do kill -9 "$pid" 2>/dev/null; done < "$FX/started"; rm -f "$FX/started" "$FX"/proc/*; }
trap 'stop_started; rm -rf "$FX"' EXIT
BZ="$FX/wine/drive_c/ProgramData/Backblaze/bzdata"
FAILED=0
is(){ if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (got '$2', want '$3')"; FAILED=$((FAILED+1)); fi; }

# The stubs record each download, installer run and client launch. The archive
# holds the two programs the script looks for, and with SIGN_IN set the
# installer leaves the files a finished sign-in does.
#
# sleep and nap take no time and go by who calls them. sleep ends the service
# watch, which runs in the background. The wait before a new download is added up, a
# line in waits for each, and the script is ended when an eleventh would start. The
# loop that waits for requests, in the background too, runs one line of STEPS at each
# nap. It is ended when there are none left, which is noted in still-there: it must
# not end by itself. The script's own wait, once all is started, is noted in up and
# ends the script after the loop and the watch.
#
# FAIL_FIRST is how many downloads go wrong, FAIL_ON names single ones, and
# FAIL_WITH says how: offline, 404, stalled, or page for the web page Backblaze
# sends when it has no such version. ASK_AT makes the page's request at that nap of
# a wait, and DURING is a command to run in the middle of a download.
#
# LIVE makes the client a real process. The script looks for processes only among
# the ones listed in the temporary folder, so it cannot stop anything else here.
cat > "$FX/run.sh" <<'EOS'
log_message(){ echo "$*" >> "$log_file"; }
REQUEST="$FX/tmp/.bb-installer-request"
ask(){ : > "$REQUEST"; }
program(){   # a process with this as the first word of its command line
    ( [ -z "${STUBBORN:-}" ] || trap '' TERM; exec -a "$1" sleep 60 ) & echo "$! $1" >> "$FX/started"
    ln -s "/proc/$!" "$FX/proc/$!"
}
curl(){
    case "$*" in
        *--output*)
            echo "$2" >> "$FX/fetched"; echo "$*" >> "$FX/curls"
            n=$(wc -l < "$FX/fetched")
            eval "${DURING:-}" >/dev/null
            case " ${FAIL_ON:-} " in *" $n "*) FAIL_FIRST=$n ;; esac
            if [ "$n" -le "${FAIL_FIRST:-0}" ]; then
                case "$FAIL_WITH" in
                    offline) printf 000; return 6 ;;
                    404)     printf 404; return 22 ;;
                    stalled) printf 'MZ part' > install_backblaze.exe; printf 200; return 28 ;;
                    page)    echo '<!DOCTYPE html>' > install_backblaze.exe; printf 200; return 0 ;;
                esac
            fi
            printf 'MZ the installer' > install_backblaze.exe; printf 200; return ;;
    esac
    echo "$*" >> "$FX/curls"
    case "$*" in
        *http_code*)   printf 200 ;;
        *-I*)          echo "content-type: application/xml" ;;
        *)             echo '<update win32_version="10.0.4.1081" />' ;;
    esac
}
7z(){ grep -q '^MZ the installer' "$4" 2>/dev/null || return 2; : > "${3#-o}/bzdoinstall.exe"; : > "${3#-o}/bzbui.exe"; }
winepath(){ echo 'C:\bzextract'; }
wine(){
    case "$*" in
        *bzdoinstall.exe*)
            echo installer >> "$FX/calls"; echo "$1" > "$FX/through"
            [ -n "${SIGN_IN:-}" ] || return 1
            mkdir -p "$BZ/bzreports"
            echo '<bzinfo/>' > "$BZ/bzinfo.xml"
            echo "$SIGN_IN" > "$BZ/bzreports/bzserv_version.txt" ;;
        *bzbui.exe*)
            echo client >> "$FX/calls"
            [ -z "${LIVE:-}" ] || program 'C:\Program Files\Backblaze\bzbui.exe' ;;
    esac
}
client_there(){   # the first one is started by the script, so the loop cannot wait for it
    grep -q client "$FX/calls" && { [ -z "${LIVE:-}" ] || [ -n "$(ls "$FX/proc")" ]; }
}
nap(){
    case "${FUNCNAME[1]}" in
        serve_requests)
            until client_there; do command sleep 0.05; done
            [ -n "${LIVE:-}" ] || wait          # a later client's line in calls
            step=$((${step:-0} + 1))
            [ "$step" -le "$(printf '%s' "${STEPS:-}" | grep -c '')" ] || { echo yes > "$FX/still-there"; exit 0; }
            eval "$(printf '%s\n' "$STEPS" | sed -n "${step}p")"
            return 0 ;;
        wait_for_retry)
            tries=$(wc -l < "$FX/fetched"); naps=$((${naps:-0} + 1))
            if [ "$tries" != "${waited_for:-}" ]; then
                [ "$(wc -l < "$FX/waits")" -lt 10 ] || exit 0
                waited_for=$tries; echo 0 >> "$FX/waits"
            fi
            sum=$(($(tail -1 "$FX/waits") + 5))
            sed -i.bak "\$s/.*/$sum/" "$FX/waits"
            [ "$naps" != "${ASK_AT:-}" ] || ask ;;
    esac
}
sleep(){
    case "${FUNCNAME[1]}" in
        start_app) wait; echo "$1" > "$FX/up"; exit 0 ;;
        stop_client) command sleep 0.1 ;;
        ensure_bzserv|watch_bzserv) echo watch >> "$FX/watched"; exit 0 ;;
        *) exit 0 ;;
    esac
}
EOS
# The script's own paths, then everything from its error handler to the end. What
# it keeps in /tmp goes to the temporary folder. nap is tried on its own below.
{
    grep -E '^(local_version_file|account_file|install_exe_path|client_launched|installer_request)=|^rm -f "\$client_launched"' "$SRC"
    awk '/^# Function to handle errors/{on=1} on{print}' "$SRC" | sed '/^nap()/,/^}/d'
} | sed -e "s#/tmp/#$FX/tmp/#" -e "s#/proc/\[#$FX/proc/[#" >> "$FX/run.sh"
mkdir "$FX/tmp" "$FX/proc"; LAUNCHED="$FX/tmp/.bb-client-launched"; REQUEST="$FX/tmp/.bb-installer-request"
grep -q '^fetch_and_install()' "$FX/run.sh" || { echo "FAIL could not find the install code in startapp.sh"; FAILED=$((FAILED+1)); }

start(){   # [VAR=value ...]: one container start on the folder as it stands; prints what ran
    stop_started
    rm -f "$FX/calls" "$FX/fetched" "$FX/log" "$FX/waits" "$FX/curls" "$FX/still-there" "$FX/up" "$FX/watched"; : > "$FX/log"; : > "$FX/waits"; : > "$FX/calls"
    env -i PATH="$PATH" FX="$FX" BZ="$BZ" WINEPREFIX="$FX/wine/" log_file="$FX/log" \
        FORCE_LATEST_UPDATE=true DISABLE_AUTOUPDATE=false BACKBLAZE_VERSION= "$@" timeout 60 bash "$FX/run.sh" >/dev/null 2>&1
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
program_pids(){ [ "$1" = bzdoinstall.exe ] && [ "$naps" -lt "${INSTALLER_UNTIL:-0}" ] && echo 100; }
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
rm "$BZ/bzinfo.xml"
is "signed in with the installer still at work: the watch leaves the service to it" \
   "$(watch SIGN_IN_AT=3 INSTALLER_UNTIL=99) $(grep -c . "$FX/recovery")" "0 0"
rm "$BZ/bzinfo.xml"
is "and starts it once the installer has ended" "$([ "$(watch SIGN_IN_AT=2 INSTALLER_UNTIL=4)" -gt 0 ] && echo yes)" yes
is "signed in from the start: the watch starts the service" "$([ "$(watch)" -gt 0 ] && echo yes)" yes
is "and records it" "$(grep -c 'starting it' "$FX/recovery" | sed 's/[1-9][0-9]*/some/')" some
rm "$BZ/bzinfo.xml"; echo 10.0.1.1069 > "$BZ/bzreports/bzserv_version.txt"
is "a version file but no account: the watch starts the service" "$([ "$(watch)" -gt 0 ] && echo yes)" yes

# ---- downloads that go wrong -------------------------------------------------------
waits(){ tr '\n' ' ' < "$FX/waits"; }
logged(){ grep -c "$1" "$FX/log"; }
new_folder
is "first install, no network at first: tried again until it works" "$(start FAIL_FIRST=3 FAIL_WITH=offline)" "installer client "
is "with a longer wait each time" "$(waits)" "30 60 120 "
is "and each failure is logged" "$(logged 'Error: INSTALLER: failed to download installer (curl exit code 6, HTTP status 000)')" 3
is "and so is each wait" "$(logged 'trying again in')" 3
new_folder
is "first install, never any network: no client is started" "$(start FAIL_FIRST=99 FAIL_WITH=offline)" ""
is "and the wait stops growing at five minutes" "$(waits)" "30 60 120 240 300 300 300 300 300 300 "
new_folder
is "first install, a download that stalls: tried again" "$(start FAIL_FIRST=1 FAIL_WITH=stalled)" "installer client "
is "every request gives up on a stall, and none has a limit on the whole download" \
   "$(grep -vc -- '--connect-timeout .* --speed-limit .* --speed-time' "$FX/curls") $(grep -c -- --max-time "$FX/curls")" "0 0"
no_version="Backblaze sent no installer for BACKBLAZE_VERSION=99.0.0.0"
for how in 404 page; do
    new_folder
    is "first install, a pinned version that does not exist ($how): no client is started" \
       "$(start BACKBLAZE_VERSION=99.0.0.0 FAIL_FIRST=99 FAIL_WITH=$how)" ""
    is "($how) the log names the version at each try" "$(logged "$no_version")" "$(wc -l < "$FX/fetched" | tr -d ' ')"
done
new_folder
is "first install, a web page instead of the installer: tried again" "$(start FAIL_FIRST=1 FAIL_WITH=page)" "installer client "
is "and with nothing pinned no version is blamed" "$(logged 'BACKBLAZE_VERSION') $(logged 'did not return an installer')" "0 1"

# What the web pages tell a closed installer from a download by.
new_folder; touch "$LAUNCHED"; start FAIL_FIRST=99 FAIL_WITH=offline >/dev/null
is "no client launched: an old mark that one was is gone" "$([ -e "$LAUNCHED" ] && echo there)" ""
start >/dev/null
is "client launched: marked" "$([ -f "$LAUNCHED" ] && echo there)" there
rm "$LAUNCHED"; echo keep > "$FX/other"; ln -s "$FX/other" "$LAUNCHED"; start >/dev/null
is "a link in its place is replaced, not written through" "$([ -L "$LAUNCHED" ] && echo link) $(cat "$FX/other")" " keep"

# Left by a start that got as far as the sign-in: the program files, no account.
new_folder; start >/dev/null
is "an unfinished sign-in and no network: tried again as well" "$(start FAIL_FIRST=2 FAIL_WITH=offline)" "installer client "

for how in offline stalled 404 page; do
    signed_in 10.0.1.1069
    is "signed in, the update cannot be downloaded ($how): the client is started" "$(start FAIL_FIRST=99 FAIL_WITH=$how)" "client "
    is "($how) with one try and no wait" "$(wc -l < "$FX/fetched") $(waits)" "1 "
done
is "signed in: the update check gives up on a stall too" "$(grep -vc -- '--connect-timeout .* --speed-limit .* --speed-time' "$FX/curls")" 0
signed_in 10.0.4.1081
is "signed in, the pinned version does not exist: the client is started" \
   "$(start BACKBLAZE_VERSION=99.0.0.0 FAIL_FIRST=99 FAIL_WITH=page)" "client "
is "and the log names the version" "$(logged "$no_version")" 1

# ---- the installer, asked for from the web page ------------------------------------
watches(){ grep -c '^watch$' "$FX/watched"; }     # noted at the first nap of each, which ends it
# One that has ended and that nobody has collected yet has no command line.
alive(){ while read -r pid name; do [ -n "$(tr -d '\0' 2>/dev/null < "/proc/$pid/cmdline")" ] && printf '%s ' "${name##*[\\/]}"; done < "$FX/started"; }
there(){ [ -e "$1" ] || [ -L "$1" ] && echo there; }

new_folder
is "closed without signing in, then asked for: the installer once more, and the client after it" \
   "$(start STEPS=ask)" "installer client installer client "
is "with one service watch" "$(watches)" 1
is "and the loop and the script still running" "$(cat "$FX/still-there" "$FX/up" | tr '\n' ' ')" "yes infinity "
is "and the request gone" "$(there "$REQUEST")" ""
is "and the client marked as launched again" "$(there "$LAUNCHED")" there
is "asked for twice: twice" "$(start STEPS="ask
ask")" "installer client installer client installer client "
is "still with one service watch" "$(watches)" 1
is "signing in on that second try works" "$(start STEPS="SIGN_IN=10.0.4.1081; ask
ask")" "installer client installer client "
is "and the request after it does nothing" "$(logged 'the client is signed in, so nothing was done')" 1

new_folder
is "the loop that waits for requests ends: the script stays up" \
   "$(start STEPS="exit 1")$(there "$FX/still-there")$(cat "$FX/up")" "installer client infinity"

# The danger is in here: nothing may happen to a client that is signed in.
for keep in both bzinfo.xml bzreports/bzserv_version.txt; do
    signed_in 10.0.4.1081
    [ "$keep" = both ] || { mv "$BZ/$keep" "$FX/kept"; rm -f "$BZ/bzinfo.xml" "$BZ/bzreports/bzserv_version.txt"; mv "$FX/kept" "$BZ/$keep"; }
    echo mine > "$FX/wine/drive_c/Program Files/Backblaze/bzbui.exe"
    is "signed in ($keep) and asked for: only the client that was there" "$(start LIVE=1 STEPS=ask)" "client "
    is "($keep) it was not stopped" "$(alive)" "bzbui.exe "
    is "($keep) nothing was downloaded and its files are the same" \
       "$(there "$FX/fetched")$(cat "$FX/wine/drive_c/Program Files/Backblaze/bzbui.exe")" mine
    is "($keep) the request is gone, the log says why and the script goes on" \
       "$(there "$REQUEST")$(logged 'the client is signed in, so nothing was done') $(cat "$FX/still-there")" "1 yes"
done

new_folder; start >/dev/null
is "signed in while the installer is downloaded: it is not run" \
   "$(start STEPS='echo mine > "$WINEPREFIX/drive_c/Program Files/Backblaze/bzbui.exe"; ask' \
            DURING='[ "$n" -lt 2 ] || { mkdir -p "$BZ"; echo "<bzinfo/>" > "$BZ/bzinfo.xml"; }')" "installer client client "
is "and the client's files are the same" "$(cat "$FX/wine/drive_c/Program Files/Backblaze/bzbui.exe")" mine
# A failed install starts a client that can be used, which this one has become.
new_folder; start >/dev/null
is "signed in during a download that fails: one new client, not two" \
   "$(start STEPS=ask FAIL_ON=2 FAIL_WITH=offline DURING='[ "$n" -lt 2 ] || { mkdir -p "$BZ"; echo "<bzinfo/>" > "$BZ/bzinfo.xml"; }')" "installer client client "
is "and no second service watch, and the script goes on" "$(watches) $(cat "$FX/still-there")" "1 yes"
is "signed in, and its update cannot be installed: one client, and the script goes on" \
   "$(start BACKBLAZE_VERSION=99.0.0.0 FAIL_FIRST=99 FAIL_WITH=page STEPS=ask) $(cat "$FX/still-there")" "client  yes"

new_folder
is "the installer is open: it is left alone, and so is the client" \
   "$(start LIVE=1 STEPS="program 'C:\\bzextract\\bzdoinstall.exe'; ask")" "installer client "
is "and both still run" "$(alive)" "bzbui.exe bzdoinstall.exe "
is "and the log says so" "$(logged 'it is already open, so nothing was done')" 1

# What is stopped is the client's own process and no other.
others="program 'C:\\Program Files\\Backblaze\\bzbuitray.exe'; program 'C:\\Program Files\\Backblaze\\bzserv.exe'
program /opt/wine/bin/wineserver; program 'grep bzbui.exe'; ask"
new_folder
is "a running client: the installer, and a new client" "$(start LIVE=1 STEPS="$others")" "installer client installer client "
is "the old client is stopped, and only that" "$(alive)" "bzbuitray.exe bzserv.exe wineserver grep bzbui.exe bzbui.exe "
new_folder
is "a client that does not close when asked is ended" "$(start LIVE=1 STUBBORN=1 STEPS=ask) $(alive)" "installer client installer client  bzbui.exe "
new_folder
is "one that cannot be stopped: no installer and no second client" "$(start LIVE=1 STEPS="kill(){ :; }; ask")" "installer client "
is "and it is still marked as launched, so that it can be asked for again" "$(there "$LAUNCHED")" there

# Requests and downloads.
new_folder
is "asked for, and the download fails: the client is back" "$(start FAIL_ON=2 FAIL_WITH=offline STEPS=ask)" "installer client client "
is "the log has the reason" "$(logged 'Error: INSTALLER: failed to download installer (curl exit code 6')$(logged 'the installer did not run. Ask for it again')" 11
is "with one service watch, and the script goes on" "$(watches) $(cat "$FX/still-there")" "1 yes"
new_folder
is "and asking again works" "$(start FAIL_ON=2 FAIL_WITH=offline STEPS="ask
ask")" "installer client client installer client "
new_folder
is "asked for in the wait before a new try: tried at once" "$(start FAIL_FIRST=3 FAIL_WITH=offline ASK_AT=2)" "installer client "
is "the wait is cut short, and the ones after it are not" "$(waits)" "10 60 120 "
new_folder
is "asked for in a download that then fails: tried again without a wait" "$(start FAIL_FIRST=1 FAIL_WITH=offline DURING=ask) $(waits)" "installer client  "
is "and in one that works: the installer does not come back once it was closed" "$(logged 'asked from the web page to run again') $(there "$REQUEST")" "0 "

# What else can be lying there.
new_folder; touch "$REQUEST"
is "a request from before the start is not acted on" "$(start FAIL_FIRST=1 FAIL_WITH=offline) $(waits)" "installer client  30 "
echo keep > "$FX/other"
is "a link is not a request" "$(start STEPS="ln -s '$FX/other' '$REQUEST'")" "installer client "
is "and is removed without touching what it points to" "$(there "$REQUEST")$(cat "$FX/other")" keep
is "nor is a folder, and the script goes on" "$(start STEPS="mkdir '$REQUEST'") $(cat "$FX/still-there")" "installer client  yes"
rmdir "$REQUEST"
if [ "$(id -u)" = 0 ]; then
    is "nor is a file of somebody else's" "$(start STEPS='ask; chown 1 "$REQUEST"')" "installer client "
fi
# The script is traced into the container log, which a loop would fill.
for loop in serve_requests wait_for_retry; do
    is "$loop waits without a trace" "$(sed -n "/^$loop()/,/^}/p" "$SRC" | grep -n 'set +x' | head -1 | cut -d: -f1)" 2
done

# The real wait, cut to a second. One that returned at once would spin.
{
    sed -n '/^nap()/,/^}/p' "$SRC" | sed 's/-t 5/-t 1/'
    echo 'sleep(){ echo "sleep $1"; return "${SLEEP_FAILS:-0}"; }'
    echo 'eval "${BREAK:-}"; from=${EPOCHREALTIME/./}; nap; rc=$?; nap; took=$((${EPOCHREALTIME/./} - from))'
    echo 'echo "$rc $([ "$took" -ge 1900000 ] && echo waited)"'
} > "$FX/nap.sh"
is "nap waits without a process, with nothing to read from" "$(bash "$FX/nap.sh" < /dev/null)" "0 waited"
is "and with no standard input at all" "$(bash "$FX/nap.sh" <&-)" "0 waited"
is "without its pipe it sleeps" "$(BREAK='_pipe=99' bash "$FX/nap.sh" | tr '\n' ' ')" "sleep 5 sleep 5 0  "
is "and says so when it cannot" "$(BREAK='_pipe=99' SLEEP_FAILS=1 bash "$FX/nap.sh" | tail -1)" "1 "
is "both loops wait with it, and with nothing else" \
   "$(sed -n -e '/^serve_requests()/,/^}/p' -e '/^wait_for_retry()/,/^}/p' "$SRC" | grep -oE '\b(nap|sleep)\b' | tr '\n' ' ')" "nap nap "

echo "$FAILED failures"
exit $(( FAILED > 0 ? 1 : 0 ))
