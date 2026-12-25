#!/usr/bin/env bash
# Behavioural test for bb-watchdog's DOWN branch, run against stubs.
#
# The property under test: a DOWN state is left to startapp's service watch
# the first time it is seen, and started by the watchdog itself when it is
# still DOWN one cooldown later. A build of 2026-09-28 broke the watch, and
# two hosts then sat DOWN for hours while the watchdog only reported it.
#
# Run:  bash tests/test-watchdog.sh
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
SRC="$HERE/../rootfs/usr/local/bin/bb-watchdog"
# Without this the paths below would start at /, so stop here if it is not made.
FX="$(mktemp -d)" && [ -d "$FX" ] || { echo "cannot make a temporary folder" >&2; exit 1; }
trap 'rm -rf "$FX"' EXIT
mkdir -p "$FX/bin" "$FX/config/bb-api"
export BB_RECOVERY_LOG="$FX/recovery.log"
export ENABLE_WATCHDOG=true

# The cooldown counts seconds rather than minutes here, bzserv_up reads a
# marker the fake wine leaves, and the recovery helper is the real one.
sed -e 's#COOLDOWN_MIN \* 60#COOLDOWN_MIN * 1#' \
    -e "s#^bzserv_up() {.*#bzserv_up() { [ -f \"$FX/bzserv-up\" ]; }#" \
    -e "s#^SWITCH=.*#SWITCH=$FX/config/bb-api/watchdog.json#" \
    -e "s#^wineserver_fds() {#wineserver_fds() { cat \"$FX/fds\" 2>/dev/null; return 0; }; _real_fds() {#" \
    -e "s#^\. /usr/local/lib/bb-record.sh.*#. $HERE/../rootfs/usr/local/lib/bb-record.sh#" \
    "$SRC" > "$FX/bb-watchdog"
chmod +x "$FX/bb-watchdog"
cat > "$FX/bin/bb-health" <<EOS
#!/bin/sh
cat "$FX/health"
EOS
cat > "$FX/bin/wine" <<EOS
#!/bin/sh
echo "wine \$*" >> "$FX/wine.log"
[ "\$1 \$2" = "net start" ] && [ -f "$FX/start-works" ] && touch "$FX/bzserv-up"
exit 0
EOS
printf '#!/bin/sh\nexec "$@"\n' > "$FX/bin/setsid"
cat > "$FX/bin/timeout" <<'EOS'
#!/bin/sh
while [ $# -gt 0 ]; do case "$1" in -k) shift 2 ;; -*) shift ;; *) break ;; esac; done
shift
exec "$@"
EOS
chmod +x "$FX/bin/"*
export PATH="$FX/bin:$PATH"

pass=0; fail=0
ok() { if eval "$1"; then pass=$((pass+1)); echo "PASS $2"; else fail=$((fail+1)); echo "FAIL $2"; fi; }
run_watchdog() {   # seconds to let it run, WATCHDOG_INTERVAL
    WATCHDOG_INTERVAL="${2:-1}" COOLDOWN_MIN=2 STALL_MIN=1 "$FX/bb-watchdog" > "$FX/out" 2>&1 &
    wd=$!
    sleep "$1"
    kill "$wd" 2>/dev/null; wait "$wd" 2>/dev/null
}

# 1. DOWN seen once: reported, nothing started.
echo "DOWN the Backblaze service (bzserv) is not running" > "$FX/health"
run_watchdog 2
ok '[ ! -f "$FX/wine.log" ]' "the first DOWN is left to the service watch: no Wine call"
ok 'grep -q "detected: DOWN.*the service watch restarts it" "$BB_RECOVERY_LOG"' "and is recorded as such"

# 2. Still DOWN one cooldown later: the watchdog starts the service and sees it up.
rm -f "$BB_RECOVERY_LOG"
touch "$FX/start-works"
run_watchdog 8
ok 'grep -q "wine net stop bzserv" "$FX/wine.log" && grep -q "wine net start bzserv" "$FX/wine.log"' \
   "the second DOWN runs net stop then net start"
ok 'grep -q "recovered: started bzserv" "$BB_RECOVERY_LOG"' "and records the recovery"
ok '[ "$(grep -c "wine net start" "$FX/wine.log")" -eq 1 ]' "one start, not one per interval"

# 3. The start does not bring it up: report it, and no false recovery line.
rm -f "$FX/wine.log" "$BB_RECOVERY_LOG" "$FX/start-works" "$FX/bzserv-up"
sed -i.bak 's/sleep 5$/sleep 0/' "$FX/bb-watchdog"      # the up-poll, 12 x 5 s, is not what is under test
run_watchdog 8
ok 'grep -q "could NOT start bzserv" "$BB_RECOVERY_LOG"' "a start that does not take is reported as such"
ok '! grep -q "recovered" "$BB_RECOVERY_LOG"' "with no recovery claimed"

# 4. OK in between resets the count: the next DOWN is a first sighting again.
rm -f "$FX/wine.log" "$BB_RECOVERY_LOG"
echo "OK" > "$FX/health"
( sleep 3; echo "DOWN the Backblaze service (bzserv) is not running" > "$FX/health" ) &
run_watchdog 5
ok '[ ! -f "$FX/wine.log" ]' "a DOWN after an OK is a first sighting: no Wine call"

# 5. wineserver near its open-file limit: bzserv is restarted to release the
# leaked handles, whatever the health state, and once per cooldown.
rm -f "$FX/wine.log" "$BB_RECOVERY_LOG"
echo "OK" > "$FX/health"; touch "$FX/start-works"
echo "35500 40960 34000" > "$FX/fds"
run_watchdog 8
ok 'grep -q "wine net stop bzserv" "$FX/wine.log" && grep -q "wine net start bzserv" "$FX/wine.log"' "at 86% of the limit bzserv is stopped and started"
ok 'grep -q "detected: wineserver has 35500 of 40960 files open (34000 on Backup.sql)" "$BB_RECOVERY_LOG"' "and the reason is recorded with the counts"
ok '[ "$(grep -c "wine net start" "$FX/wine.log")" -eq 1 ]' "once, not once per interval"
rm -f "$FX/wine.log" "$BB_RECOVERY_LOG"
echo "30000 40960 28000" > "$FX/fds"
run_watchdog 4
ok '[ ! -f "$FX/wine.log" ]' "below the threshold nothing is restarted"
rm -f "$FX/fds"

# 6. A safety freeze is logged once and does not start the cooldown, so a HANG
# that appears during it is acted on at the next check, not one cooldown later.
rm -f "$BB_RECOVERY_LOG"
echo "FROZEN Backblaze has safety-frozen this backup" > "$FX/health"
( sleep 3; echo "HANG transmit log idle 25m" > "$FX/health" ) &
WATCHDOG_INTERVAL=1 COOLDOWN_MIN=30 STALL_MIN=1 "$FX/bb-watchdog" > "$FX/out" 2>&1 &
wd=$!; sleep 6; kill "$wd" 2>/dev/null; wait "$wd" 2>/dev/null
ok '[ "$(grep -c FROZEN "$FX/out")" -eq 1 ]' "a safety freeze is logged once"
ok '! grep -q "unrecognised" "$FX/out"' "and is not called unrecognised"
ok 'grep -q "detected: HANG" "$BB_RECOVERY_LOG"' "a HANG during a freeze is acted on without waiting out a cooldown"

# 7. Leading zeros are decimal. dash reads 010 as octal in arithmetic and exits
# on 08, which happened at the first fault the watchdog saw.
zeros() {   # VAR=value ...: one short run on a HANG
    env WATCHDOG_INTERVAL=1 "$@" "$FX/bb-watchdog" > "$FX/out" 2>&1 &
    wd=$!; sleep 3; kill -0 "$wd" 2>/dev/null && alive=yes || alive=no
    kill "$wd" 2>/dev/null; wait "$wd" 2>/dev/null
}
zeros COOLDOWN_MIN=08 STALL_MIN=5
ok '[ "$alive" = yes ] && grep -q "cooldown 8m" "$FX/out"' "COOLDOWN_MIN=08 is 8, and a fault does not end the watchdog"
zeros COOLDOWN_MIN=5 STALL_MIN=08
ok '[ "$alive" = yes ] && grep -q "cooldown 18m" "$FX/out"' "STALL_MIN=08 is 8"
echo "8 100 0" > "$FX/fds"
zeros FD_RESTART_PCT=09
ok '[ "$alive" = yes ]' "FD_RESTART_PCT=09 does not end it either"
rm -f "$FX/fds"
zeros COOLDOWN_MIN=000 STALL_MIN=5
ok 'grep -q "cooldown 15m" "$FX/out"' "COOLDOWN_MIN=000 is 0, which is raised above STALL_MIN"
zeros WATCHDOG_INTERVAL=0
ok 'grep -q "checking every 300s" "$FX/out"' "WATCHDOG_INTERVAL=0 falls back to the default"

# 8. The Settings switch, through the service script that starts the watchdog.
# Its one-minute polls are shortened, and the paths point at the copies here.
echo "OK" > "$FX/health"
SW="$FX/config/bb-api/watchdog.json"; ST="$FX/state"
sed -i.bak "s#/tmp/.bb-watchdog-state#$ST#" "$FX/bb-watchdog"
sed -e "s#^SWITCH=.*#SWITCH=$SW#" -e "s#^STATE_FILE=.*#STATE_FILE=$ST#" \
    -e 's#sleep 60#sleep 1#; s#sleep 5$#sleep 1#' \
    -e "s#/usr/local/bin/bb-watchdog#$FX/bb-watchdog#" \
    "$HERE/../rootfs/etc/services.d/bb-watchdog/run" > "$FX/run"
chmod +x "$FX/run"
up() { grep -l "$FX/[b]b-watchdog" /proc/[0-9]*/cmdline 2>/dev/null | grep -q .; }
becomes() {   # up|parked: whether the watchdog and the state file get there within ten seconds
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        if [ "$1" = up ]; then up && grep -q enabled "$ST" && return 0
        else ! up && grep -q disabled "$ST" && return 0; fi
        sleep 1
    done
    return 1
}
service() {   # value for ENABLE_WATCHDOG
    ENABLE_WATCHDOG="$1" WATCHDOG_INTERVAL=1 "$FX/run" > "$FX/out" 2>&1 & svc=$!
}
stop_service() {
    kill "$svc" 2>/dev/null; wait "$svc" 2>/dev/null
    for c in $(grep -l "$FX/[b]b-watchdog" /proc/[0-9]*/cmdline 2>/dev/null); do c="${c#/proc/}"; kill "${c%/cmdline}" 2>/dev/null; done
}
if [ -d /proc/self ]; then
    rm -f "$SW"; service false
    ok 'becomes parked' "variable off and no switch: parked"
    echo '{"enabled": true}' > "$SW"
    ok 'becomes up' "switched on: the watchdog starts"
    rm -f "$SW"
    ok 'becomes parked' "back to following the variable, which is off: it stops"
    echo '{"enabled": true}' > "$SW"
    ok 'becomes up' "switched on again: it starts again"
    echo '{"enabled": false}' > "$SW"
    ok 'becomes parked' "switched off: it stops"
    echo '{"enabled": true}' > "$SW"
    ok 'becomes up' "and on once more, without a container restart"
    stop_service
    echo '{"enabled": false}' > "$SW"; service true
    ok 'becomes parked' "variable on and switched off: parked"
    rm -f "$SW"
    ok 'becomes up' "back to following the variable, which is on: it starts"
    stop_service
fi

# 9. Before the first sign-in the OK carries a sentence. It is still an OK.
sed -n 's/^ *echo "\(OK .*\)"$/\1/p' "$HERE/../rootfs/usr/local/bin/bb-health" > "$FX/health"
rm -f "$FX/wine.log" "$BB_RECOVERY_LOG"
run_watchdog 3
ok 'grep -q "^OK .*sign-in" "$FX/health" && ! grep -q "unhealthy\|unrecognised\|detected" "$FX/out"' "an OK that names the sign-in is healthy"
ok '[ ! -f "$FX/wine.log" ] && [ ! -f "$BB_RECOVERY_LOG" ]' "and nothing is done about it"

# 6. An interval of 0 is the default, not a loop with no pause in it.
echo "OK" > "$FX/health"
run_watchdog 1 0
ok 'grep -q "checking every 300s" "$FX/out"' "WATCHDOG_INTERVAL=0 falls back to 300"

echo "$pass passed, $fail failed"
[ "$fail" -eq 0 ]
