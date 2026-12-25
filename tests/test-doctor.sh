#!/usr/bin/env bash
# Behavioural tests for bb-doctor's stale-lock respawn-loop check, run against a
# fixture tree.
#
# The property under test is the repair gate: "bb-doctor --fix" removes the
# four-hour lock, and a wrongly removed lock lets a second pass run against
# backup state a live one still owns. So the lock must go ONLY on the full
# respawn signature - lock present, grab failures still being written to
# today's log, and no bztransmit old enough to have created the lock - and any
# unreadable input must read as "keep the lock".
#
# Run:  bash tests/test-doctor.sh
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
SRC="$HERE/../rootfs/usr/local/bin/bb-doctor"
# Without this the paths below would start at /, so stop here if it is not made.
FX="$(mktemp -d)" && [ -d "$FX" ] || { echo "cannot make a temporary folder" >&2; exit 1; }
trap 'rm -rf "$FX"' EXIT
PFX="$FX/config/wine/"
BZ="${PFX}dosdevices/c:/ProgramData/Backblaze/bzdata"
mkdir -p "$BZ/bzlogs/bztransmit" "$BZ/bzbackup" "${PFX}drive_c" "$FX/proc" "$FX/bin"
LOGCUR="$BZ/bzlogs/bztransmit/bztransmit$(date +%d).log"
LOCK="$BZ/bzbackup/lock_bzfileid_4_hour_lock.lck"

# Point the script's /proc scans at the fixture. The data paths follow from
# WINEPREFIX. Stub the two external commands: bb-health answers OK so the
# doctor's check decides, and curl answers reachable instantly. The patched Wine
# goes in front of PATH, so its folder comes out or the stub below is not the one run.
sed -e "s#/proc/\[0-9\]\*/cmdline#$FX/proc/[0-9]*/cmdline#g" \
    -e "s#^MEMINFO=.*#MEMINFO=$FX/meminfo#" \
    -e "s#^CG_EVENTS=.*#CG_EVENTS=$FX/memory.events#" \
    -e "s#^PRESSURE=/sys.*#PRESSURE=$FX/memory.pressure#" \
    -e "s#^\[ -r \"\$PRESSURE\" \] || PRESSURE=.*#:#" \
    -e "s#\"/proc/\$p/cmdline\"#\"$FX/proc/\$p/cmdline\"#g" \
    -e "s#^stop_process() { kill \"\$1\" 2>/dev/null; }#stop_process() { rm -rf \"$FX/proc/\$1\"; }#" \
    -e "s#/proc/uptime#$FX/proc/uptime#g" \
    -e "s#/opt/wine/bin:##" \
    -e "s#^wineserver_fds() {#wineserver_fds() { cat \"$FX/fds\" 2>/dev/null; return 0; }; _real_fds() {#" \
    "$SRC" > "$FX/bb-doctor"
chmod +x "$FX/bb-doctor"
printf '#!/bin/sh\necho OK\n' > "$FX/bin/bb-health"
printf '#!/bin/sh\nexit 0\n' > "$FX/bin/curl"
chmod +x "$FX/bin/bb-health" "$FX/bin/curl"
# The doctor bounds its Wine calls with coreutils timeout and util-linux setsid,
# both in the image. A dev laptop may lack either. Stand-ins that just run the
# command keep the test about the doctor rather than the machine it runs on.
if ! command -v setsid >/dev/null 2>&1; then
    printf '#!/bin/sh\nexec "$@"\n' > "$FX/bin/setsid"; chmod +x "$FX/bin/setsid"
fi
if ! command -v timeout >/dev/null 2>&1; then
    cat > "$FX/bin/timeout" <<'EOF'
#!/bin/sh
while [ $# -gt 0 ]; do case "$1" in -k) shift 2 ;; -*) shift ;; *) break ;; esac; done
shift   # the duration
exec "$@"
EOF
    chmod +x "$FX/bin/timeout"
fi
# On macOS (dev laptops) stat -c is BSD stat, so shim GNU-style stat -c %Y.
if ! stat -c %Y "$FX" >/dev/null 2>&1; then
    cat > "$FX/bin/stat" <<'EOF'
#!/usr/bin/env bash
if [ "$1" = "-c" ] && [ "$2" = "%Y" ]; then
    perl -e 'my @s=stat($ARGV[0]) or exit 1; print $s[9],"\n"' "$3"
elif [ "$1" = "-c" ] && [ "$2" = "%d:%i" ]; then
    perl -e 'my @s=stat($ARGV[0]) or exit 1; print "$s[0]:$s[1]\n"' "$3"
else
    exec /usr/bin/stat "$@"
fi
EOF
    chmod +x "$FX/bin/stat"
fi

FAILED=0
UP=8000000   # fixture /proc/uptime, seconds since boot
has(){ if grep -q "$2" <<<"$1"; then echo "PASS $3"; else echo "FAIL $3 (missing '$2')"; FAILED=$((FAILED+1)); fi; }
locked(){ if [ -f "$LOCK" ]; then echo "PASS $1"; else echo "FAIL $1 (lock was removed)"; FAILED=$((FAILED+1)); fi; }
unlocked(){ if [ -f "$LOCK" ]; then echo "FAIL $1 (lock still present)"; FAILED=$((FAILED+1)); else echo "PASS $1"; fi; }
mkproc(){ rm -rf "$FX/proc"; mkdir -p "$FX/proc"; echo "$UP.00 $UP.00" > "$FX/proc/uptime"; local pid=100
  for cmd in "$@"; do mkdir -p "$FX/proc/$pid"; printf '%s' "$cmd" | tr ' ' '\0' > "$FX/proc/$pid/cmdline"; pid=$((pid+1)); done; }
# Give /proc/PID a stat file making the process AGE_S seconds old (starttime is
# the 20th field after the comm). mkproc assigns pids from 100 in argument
# order. Without a stat file the process age is unreadable, and the doctor must
# treat it as old enough to own the lock (fail safe).
# The third argument is the parent pid, a live parent when omitted.
procage(){ printf '%s (bztransmit.exe) S %s 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 %s 0\n' \
  "$1" "${3:-99}" $(( (UP - $2) * 100 )) > "$FX/proc/$1/stat"; }
agef(){ perl -e 'my $t=time-$ARGV[1]; utime $t,$t,$ARGV[0]' "$1" "$2"; }
spam(){ for i in $(seq 1 "$1"); do echo "10:00:0$i - Failed to grab fourHourLock lock (DoBackupPass.cpp:111)"; done; }
# --fix actions are recorded through bb-record.sh into the recovery log the
# monitor reads. The library is sourced by absolute path, redirected here.
sed -i.bak "s#^\. /usr/local/lib/bb-record.sh#. $HERE/../rootfs/usr/local/lib/bb-record.sh#" "$FX/bb-doctor" && rm -f "$FX/bb-doctor.bak"
export BB_RECOVERY_LOG="$FX/recovery.log"
# The doctor's drives and its other parts come from the fixture too: in a real
# container they are the user's drives, and --fix rewrites the stamp on one.
export BB_DRIVE_ROOT="$FX/mnt" BB_DOCTOR_LIB="$FX/lib"
mkdir -p "$BB_DRIVE_ROOT" "$BB_DOCTOR_LIB"
run(){ env WINEPREFIX="$PFX" PATH="$FX/bin:$PATH" "$FX/bb-doctor" "$@" 2>/dev/null; }

# The full wedge signature: a 30-minute lock nothing live created, grab
# failures being written to today's log right now, and only a seconds-old
# bztransmit alive (the respawn loop).
wedge(){ mkproc "bzserv.exe" "bztransmit.exe -doBackupPass"; procage 101 5
  touch "$LOCK"; agef "$LOCK" 1800; spam 8 > "$LOGCUR"; }

# 1. the full signature is reported as a problem, and without --fix nothing moves
wedge
out="$(run)"
has "$out" "bztransmit respawning against it" "respawn wedge is reported as a problem"
locked "without --fix the lock is untouched"

# 2. --fix removes the lock on the full signature
wedge
out="$(run --fix)"
has "$out" "removed the stale four-hour lock" "--fix reports the removal"
unlocked "--fix removes the stale lock"

# 3. a bztransmit older than the grace window may own the lock: keep it
wedge; procage 101 600
out="$(run --fix)"
has "$out" "no stall detected" "long-running bztransmit reads as healthy here"
locked "--fix keeps a lock a long-running bztransmit may own"

# 4. FAIL-SAFE: an unreadable start time counts as long-running
wedge; rm "$FX/proc/101/stat"
run --fix >/dev/null
locked "--fix keeps the lock when the process age is unreadable"

# 5. no grab failures in today's log: not a wedge, whatever the lock's age
wedge; echo "10:00:01 - normal transmit line" > "$LOGCUR"
run --fix >/dev/null
locked "--fix keeps the lock without fresh grab failures"

# 6. failures that stopped minutes ago are not a live respawn loop
wedge; agef "$LOGCUR" 900
run --fix >/dev/null
locked "--fix keeps the lock when the failures are no longer being written"

# 7. a lock younger than the grace window may belong to the pass that just
#    started: keep it
wedge; touch "$LOCK"
run --fix >/dev/null
locked "--fix keeps a lock younger than the grace window"

# ---- host memory: info on a large host, warning on a small one, warning on pressure --
meminfo(){ printf 'MemTotal: %d kB\nMemAvailable: %d kB\nSwapTotal: %d kB\nSwapFree: %d kB\n' $(($1*1048576)) $(($2*1048576)) $(($3*1048576)) $(($4*1048576)) > "$FX/meminfo"; }
printf 'low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\n' > "$FX/memory.events"
printf 'some avg10=0.00 avg60=0.00 avg300=0.00 total=0\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n' > "$FX/memory.pressure"
mkproc "bzserv.exe"; rm -f "$LOCK"; : > "$LOGCUR"
meminfo 62 40 0 0
R="$(run)"; has "$R" "\[info\] no swap; the client's passes peak at 4 to 6 GB" "memory: a large host without swap gets an info line"
has "$R" "ok, 1 info, " "memory: and the info is counted in the summary rather than as a warning"
if grep -q "\[warn\] no swap" <<<"$R"; then echo "FAIL memory: the large-host swap line must not be a warning"; FAILED=$((FAILED+1)); else echo "PASS memory: the large-host swap line is not a warning"; fi
meminfo 62 40 31 31
has "$(run)" "\[ ok \] 31 GB swap available" "memory: a large host with swap is plain ok"
meminfo 9 4 0 0
has "$(run)" "\[warn\] 9 GB host RAM and no swap - a memory peak becomes an out-of-memory kill" "memory: a small host without swap is still a warning"
meminfo 9 4 31 31
has "$(run)" "\[ ok \] 9 GB host RAM, with 31 GB swap to absorb the peaks" "memory: a small host with swap is ok"
meminfo 62 40 0 0
printf 'low 0\nhigh 0\nmax 0\noom 2\noom_kill 2\n' > "$FX/memory.events"
has "$(run)" "\[warn\] 2 processes in this container killed by the out-of-memory killer" "memory: out-of-memory kills in the container's accounting warn on any host"
printf 'low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\n' > "$FX/memory.events"
printf 'some avg10=5.00 avg60=4.00 avg300=3.50 total=1\nfull avg10=2.00 avg60=1.50 avg300=1.25 total=1\n' > "$FX/memory.pressure"
has "$(run)" "\[warn\] memory pressure: every task stalled on memory for 1.2% of the last five minutes" "memory: the kernel's pressure figure warns on any host"
printf 'some avg10=0.00 avg60=0.00 avg300=0.00 total=0\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n' > "$FX/memory.pressure"
meminfo 9 0 8 1
has "$(run)" "\[warn\] swap is three quarters used with under 1 GB of RAM available" "memory: nearly full swap with no RAM left warns"
# What a machine sold as 16 GB reports, and a virtual one, and small swap. The
# file is in kB, so these are given as the kernel gives them.
memkb(){ printf 'MemTotal: %d kB\nMemAvailable: 8000000 kB\nSwapTotal: %d kB\nSwapFree: %d kB\n' "$1" "$2" "$2" > "$FX/meminfo"; }
memkb 16307252 0
has "$(run)" "\[ ok \] 16 GB host RAM$" "memory: a 16 GB host is called that, and is not a small one"
memkb 16000000 0
has "$(run)" "\[info\] no swap" "memory: nor is a 16 GB virtual machine"
memkb 8000000 1000000
has "$(run)" "\[ ok \] 8 GB host RAM, with 976 MB swap to absorb the peaks" "memory: swap under 1 GB is not called none"
memkb 8000000 400000
has "$(run)" "with 390 MB swap" "memory: however little there is"
memkb 12000000 0
has "$(run)" "\[warn\] 11 GB host RAM and no swap" "memory: a 12 GB host without swap is still a warning"
rm -f "$FX/meminfo"

# ---- the drives and the script's other parts are the ones it is pointed at -------
# Also what keeps this suite away from the real ones in a container.
mkdir -p "$BB_DRIVE_ROOT/drive_q"
for p in asuser drives config passes skipped; do echo "OK 'part $p from the fixture'" > "$BB_DOCTOR_LIB/bb-doctor-$p.sh"; done
out="$(run)"
has "$out" "\[FAIL\] $BB_DRIVE_ROOT/drive_q is mounted but not mapped" "paths: a drive is looked for where BB_DRIVE_ROOT says"
[ "$(grep -c "part .* from the fixture" <<<"$out")" = 5 ] && echo "PASS paths: all five parts come from BB_DOCTOR_LIB" || { echo "FAIL paths: not all five parts come from BB_DOCTOR_LIB"; FAILED=$((FAILED+1)); }
run --fix >/dev/null
[ "$(readlink "${PFX}dosdevices/q:")" = "$BB_DRIVE_ROOT/drive_q/" ] && echo "PASS paths: --fix links the drive found there" || { echo "FAIL paths: --fix did not link the drive"; FAILED=$((FAILED+1)); }
[ -z "$(find "${PFX}dosdevices" -lname '/drive_*')" ] && echo "PASS paths: and nothing outside the fixture" || { echo "FAIL paths: a drive outside the fixture was linked"; FAILED=$((FAILED+1)); }
rm -rf "$BB_DRIVE_ROOT/drive_q" "${PFX}dosdevices/q:" "$BB_DOCTOR_LIB"/*

# ---- the three on-demand repairs: service, stuck pass, manifest ---------------------
# The fixture's wine stub "starts" the service by putting a bzserv.exe entry in
# the fake process table. stop_process is stood in for by removing an entry.
cat > "$FX/bin/wine" <<EOF
#!/bin/sh
case "\$1 \$2 \$3" in "net start bzserv") mkdir -p "$FX/proc/900"; printf 'C:\\\\Program Files\\\\Backblaze\\\\bzserv.exe' > "$FX/proc/900/cmdline";; esac
EOF
chmod +x "$FX/bin/wine"
mkdir -p "$PFX/drive_c/Program Files/Backblaze"; : > "$PFX/drive_c/Program Files/Backblaze/bzserv.exe"
rm -f "$LOCK"; : > "$LOGCUR"
mkproc "bzbui.exe -noquiet"
OUT="$(run --fix)"
has "$OUT" "\[info\] the Backblaze service (bzserv) is not running, as expected before the first sign-in" "service: not running before the first sign-in is not a fault"
grep -q "started the Backblaze service" <<<"$OUT" && { echo "FAIL service: --fix started it with nobody signed in"; FAILED=$((FAILED+1)); } || echo "PASS service: and --fix leaves it alone"
rm -rf "$FX/proc/900"; echo '<bzinfo/>' > "$BZ/bzinfo.xml"
has "$(run)" "\[FAIL\] the Backblaze service (bzserv) is not running" "service: GUI up with no bzserv is reported"
has "$(run --fix)" "fixed: started the Backblaze service" "service: --fix starts it and sees it running"
mkproc "bzbui.exe -noquiet" "bzserv.exe"
has "$(run)" "\[ ok \] the Backblaze service (bzserv) is running" "service: both up is fine"
printf '#!/bin/sh\necho "HANG a push child has been alive 25m (threshold 20m) without finishing its chunk"\nexit 1\n' > "$FX/bin/bb-health"
mkproc "bzserv.exe" "bztransmit.exe -prepare_bzcombs" "bztransmit.exe -threadpush foo.xml"
has "$(run)" "re-run with --fix to stop the stuck pass" "hang: without --fix the pass is left alone and the repair named"
[ -d "$FX/proc/101" ] && [ -d "$FX/proc/102" ] && echo "PASS hang: and nothing was stopped" || { echo "FAIL hang: processes stopped without --fix"; FAILED=$((FAILED+1)); }
has "$(run --fix)" "fixed: stopped the stuck pass and 1 upload child" "hang: --fix stops the child and the pass"
[ ! -d "$FX/proc/101" ] && [ ! -d "$FX/proc/102" ] && [ -d "$FX/proc/100" ] && echo "PASS hang: both bztransmit gone, bzserv untouched" || { echo "FAIL hang: wrong processes stopped"; FAILED=$((FAILED+1)); }
printf '#!/bin/sh\necho OK\n' > "$FX/bin/bb-health"
mkdir -p "$PFX/drive_c/windows/system32" "$PFX/drive_c/windows/syswow64"
rm -f "$PFX/drive_c/windows/system32/rundll32.exe.manifest" "$PFX/drive_c/windows/syswow64/rundll32.exe.manifest"
has "$(run)" "\[warn\] supportedOS manifest missing in: system32 syswow64" "manifest: a missing manifest is reported"
has "$(run --fix)" "fixed: wrote the supportedOS manifest into: system32 syswow64" "manifest: --fix writes it"
grep -q "	doctor	wrote the supportedOS manifest" "$FX/recovery.log" && echo "PASS record: the repair is in the recovery log" || { echo "FAIL record: the repair was not recorded"; FAILED=$((FAILED+1)); }
grep -q '8e0f7a12-bfb3-4fe8-b9a5-48fd50a15a9a' "$PFX/drive_c/windows/syswow64/rundll32.exe.manifest" && echo "PASS manifest: with the Windows 10 supportedOS id" || { echo "FAIL manifest: file content wrong"; FAILED=$((FAILED+1)); }
has "$(run)" "\[ ok \] rundll32 supportedOS manifest present" "manifest: and it is present afterwards"

# ---- the passes drop-in: an inherit whose progress file never reached done -------
PDROP="$HERE/../rootfs/usr/local/lib/bb-doctor-passes.sh"
mkdir -p "$BZ/bzinherit"
printf '<status inherit_stage="tbs_after_files_swap" prog_out_of_thousand="600" />\n' > "$BZ/bzinherit/bz_ibs_progress.xml"
printf '2026-09-27 21:23:18 1012 - STARTBACKUP\n2026-09-27 21:32:55 1012 - bz_done file recorded for upload: x\n' > "$LOGCUR"
agef "$BZ/bzinherit/bz_ibs_progress.xml" 86400
PR="$(env PATH="$FX/bin:$PATH" sh -c 'BZ="$1"; OK(){ echo "[ok] $*"; }; WARN(){ echo "[warn] $*"; }; BAD(){ echo "[FAIL] $*"; }; NOTE(){ echo "  $*"; }; . "$2"' _ "$BZ" "$PDROP" 2>&1)"
has "$PR" "inherit of the backup state finished earlier (its progress file stopped at tbs_after_files_swap, 60%" "passes: a day-old progress file with passes since is reported as finished"
agef "$BZ/bzinherit/bz_ibs_progress.xml" 60
PR="$(env PATH="$FX/bin:$PATH" sh -c 'BZ="$1"; OK(){ echo "[ok] $*"; }; WARN(){ echo "[warn] $*"; }; BAD(){ echo "[FAIL] $*"; }; NOTE(){ echo "  $*"; }; . "$2"' _ "$BZ" "$PDROP" 2>&1)"
has "$PR" "inherit of the backup state is in progress: tbs_after_files_swap, 60%" "passes: a fresh progress file is still an inherit in progress"
rm -rf "$BZ/bzinherit"
# Lost locks: the advice follows what the running Wine was started with, because
# more than one image has the fix.
cp "$LOGCUR" "$FX/transmit.keep"
for i in 1 2 3; do echo "2026-09-27 22:0$i:00 1012 - Lost four hour lock"; done >> "$LOGCUR"
lost(){ rm -f "$FX/pl-applied"; [ -z "$1" ] || echo "WINE_SERVICE_TOKEN=$1" > "$FX/pl-applied"
  env PATH="$FX/bin:$PATH" BB_WS_APPLIED="$FX/pl-applied" ${2:+BB_WS_MANIFEST="$2"} BB_WS_REGISTRY="$HERE/../rootfs/usr/local/share/bb64/wine-switches.tsv" \
    sh -c 'set -u; BZ="$1"; OK(){ echo "[ok] $*"; }; WARN(){ echo "[warn] $*"; }; BAD(){ echo "[FAIL] $*"; }; NOTE(){ echo "  $*"; }; [ -z "${BB_WS_MANIFEST:-}" ] || . "$3"; . "$2"' _ "$BZ" "$PDROP" "$HERE/../rootfs/usr/local/lib/bb-wine-switches.sh" 2>&1; }
hasnt(){ if grep -q "$2" <<<"$1"; then echo "FAIL $3 (found '$2')"; FAILED=$((FAILED+1)); else echo "PASS $3"; fi; }
PR="$(lost 1)"
has "$PR" "lost its four-hour lock 3 times" "passes: lost locks are a problem"
has "$PR" "this is something else: run bb-report" "passes: with the service token on, the known cause is ruled out"
hasnt "$PR" "BACKBLAZE_VERSION\|unpatched Wine" "passes: and nobody is told to pin the client or change image"
PR="$(lost 0)"
has "$PR" "Turn on the service token" "passes: with it off, the advice is to turn it on"
hasnt "$PR" "BACKBLAZE_VERSION" "passes: rather than to pin the client"
has "$(lost "")" "set BACKBLAZE_VERSION=10.0.1.1069" "passes: on WineHQ's Wine the advice is the pin"
printf 'upstream wine-token-localsystem\nupstream wine-debug-privilege-bypass\n' > "$FX/pl-manifest"
has "$(lost "" "$FX/pl-manifest")" "this is something else" "passes: a Wine that has the fix from upstream counts as fixed"
mv "$FX/transmit.keep" "$LOGCUR"

# ---- the beta's source-drive drop-in: identity by the client's format ------------
# bzvol_id.xml carries bzVolumeGuid="v00" + 25 hex. bzvolumes.xml maps each id to
# a mount point as hex (443a5c is D:\). Captured from a live container on
# 2026-09-21. The earlier check looked for a GUID shape that never occurs and
# raised a false warning on one user's drive while missing a real one.
DROP="$HERE/../rootfs/usr/local/lib/bb-doctor-drives.sh"
VOLS="$BZ/bzvolumes.xml"
KNOWN_D=v00121e7007550b3825692e70910; KNOWN_E=v000d1c7004550b3825692e70910
printf '<bzvolumes>\n<bzvolume bzVolumeGuid="%s" mountPointPathHex="443a5c" typeOfVolumeTwoCharCode="gm" />\n<bzvolume bzVolumeGuid="%s" mountPointPathHex="453a5c" typeOfVolumeTwoCharCode="gm" />\n</bzvolumes>\n' "$KNOWN_D" "$KNOWN_E" > "$VOLS"
# The stamp as captured: <bzvolume vguid="..." associated_hguid="..." />.
mkdrive(){ mkdir -p "$FX/drive_$1/.bzvol"; ln -sfn "$FX/drive_$1" "${PFX}dosdevices/$1:"; [ -n "$2" ] && printf '<?xml version="1.0" encoding="UTF-8" ?>\n<contents>\n<bzvolume vguid="%s" associated_hguid="%s" />\n</contents>\n' "$2" "${3:-a279b04955a1845499e60219}" > "$FX/drive_$1/.bzvol/bzvol_id.xml"; :; }
# This install's identity, as bzinstall.xml carries it (attribute name captured 2026-09-22).
mkdir -p "${PFX}drive_c/Program Files/Backblaze"
printf '<?xml version="1.0"?>\n<bzinstall hguid="a279b04955a1845499e60219" version="10.0.3.1075" />\n' > "${PFX}drive_c/Program Files/Backblaze/bzinstall.xml"
mkdrive d "$KNOWN_D"                         # stamped with the id the client has for D:
mkdrive e "v00aaaaaaaaaaaaaaaaaaaaaaaaa"      # stamped by another install; the client has a record for E:
mkdrive f ""; : > "$FX/drive_f/.bzvol/bzvol_id.xml"   # stamp present but empty, and no record for F:
mkdrive g "$KNOWN_E"                         # the id the client knows as E:, now mapped as G:
mkdrive h ""                                 # .bzvol with no stamp yet
KNOWN_I=v00ffffffffffffffffffffffff1
printf '<bzvolume bzVolumeGuid="%s" mountPointPathHex="493a5c" typeOfVolumeTwoCharCode="gm" />\n' "$KNOWN_I" >> "$VOLS"
mkdrive i "$KNOWN_I" "0000000000000000deadbeef"  # right volume id, stamped for another computer identity
# Two records for one letter, an old drive and the current one (a user's list on
# 2026-09-22): the stamp matching either is recognised, and the value to restore
# is the record most recently seen attached, not the first in the file.
OLD_K=v000000000000000000000000001; CUR_K=v000000000000000000000000002
printf '<bzvolume bzVolumeGuid="%s" mountPointPathHex="4b3a5c" typeOfVolumeTwoCharCode="gm" lastTimeVolumeWasSeenAttachedGmtMillis="1700000000000" />\n<bzvolume bzVolumeGuid="%s" mountPointPathHex="4b3a5c" typeOfVolumeTwoCharCode="gm" lastTimeVolumeWasSeenAttachedGmtMillis="1790000000000" />\n' "$OLD_K" "$CUR_K" >> "$VOLS"
mkdrive k "$CUR_K"
printf '<bzvolume bzVolumeGuid="%s" mountPointPathHex="4c3a5c" typeOfVolumeTwoCharCode="gm" lastTimeVolumeWasSeenAttachedGmtMillis="1700000000000" />\n<bzvolume bzVolumeGuid="%s" mountPointPathHex="4c3a5c" typeOfVolumeTwoCharCode="gm" lastTimeVolumeWasSeenAttachedGmtMillis="1790000000000" />\n' "v000000000000000000000000003" "v000000000000000000000000004" >> "$VOLS"
mkdrive l "v00fffffffffffffffffffffffff"
# One drive with a large sparse file for the read-speed sample. The others have none.
mkdir -p "$FX/drive_d/media"; dd if=/dev/zero of="$FX/drive_d/media/film.mkv" bs=1M count=0 seek=300 2>/dev/null
DR="$(cd "$FX" && sh -c 'PREFIX="$1"; BZ="$2"; OK(){ echo "[ok] $*"; }; WARN(){ echo "[warn] $*"; }; BAD(){ echo "[FAIL] $*"; }; NOTE(){ echo "  $*"; }; . "$3"' _ "$PFX" "$BZ" "$DROP" 2>&1)"
if date +%s%N 2>/dev/null | grep -qE '^[0-9]{16,}$'; then
  has "$DR" "D: reads at about [0-9]* MB/s (64 MB sample)" "drives: read speed is measured on a drive with a large file"
else
  has "$DR" "D: read speed not measured (could not read .*, or no high-resolution clock)" "drives: without a high-resolution clock the read speed is not invented"
fi
has "$DR" "E: read speed not measured: no file over 64 MB within 3 levels" "drives: no large file means no measurement, said plainly, three levels by default"
# The depth setting: a file four levels down is missed at the default and found
# with "until a file is found". The Settings tab writes the conf file.
mkdir -p "$FX/drive_e/a/b/c"; dd if=/dev/zero of="$FX/drive_e/a/b/c/deep.mkv" bs=1M count=0 seek=200 2>/dev/null
DRS="$(cd "$FX" && sh -c 'PREFIX="$1"; BZ="$2"; OK(){ echo "[ok] $*"; }; WARN(){ echo "[warn] $*"; }; BAD(){ echo "[FAIL] $*"; }; NOTE(){ echo "  $*"; }; sed "s#/config/bb-api/doctor.json#$4#" "$3" > "$4.sh"; . "$4.sh"' _ "$PFX" "$BZ" "$DROP" "$FX/doctor.json" 2>&1)"
has "$DRS" "E: read speed not measured: no file over 64 MB within 3 levels" "drives: a file four levels down is not found at the default depth"
printf '{"read_depth": 3, "read_until_found": true}\n' > "$FX/doctor.json"
DRS="$(cd "$FX" && sh -c 'PREFIX="$1"; BZ="$2"; OK(){ echo "[ok] $*"; }; WARN(){ echo "[warn] $*"; }; BAD(){ echo "[FAIL] $*"; }; NOTE(){ echo "  $*"; }; . "$4.sh"' _ "$PFX" "$BZ" "$DROP" "$FX/doctor.json" 2>&1)"
if date +%s%N 2>/dev/null | grep -qE '^[0-9]{16,}$'; then has "$DRS" "E: reads at about [0-9]* MB/s" "drives: with until-found on, the deep file is measured"; fi
printf '{"read_depth": 4, "read_until_found": false}\n' > "$FX/doctor.json"
DRS="$(cd "$FX" && sh -c 'PREFIX="$1"; BZ="$2"; OK(){ echo "[ok] $*"; }; WARN(){ echo "[warn] $*"; }; BAD(){ echo "[FAIL] $*"; }; NOTE(){ echo "  $*"; }; . "$4.sh"' _ "$PFX" "$BZ" "$DROP" "$FX/doctor.json" 2>&1)"
if date +%s%N 2>/dev/null | grep -qE '^[0-9]{16,}$'; then has "$DRS" "E: reads at about [0-9]* MB/s" "drives: a depth of four from the setting finds it too"; fi
rm -f "$FX/doctor.json"; rm -rf "$FX/drive_e/a"
has "$DR" "\[ok\] D: the client recognises this drive (id $KNOWN_D)" "drives: a stamp matching the client's record for that letter is recognised"
has "$DR" "\[warn\] E: the client does not recognise this drive's identity" "drives: a stamp from another install is a warning"
has "$DR" "record for E: is $KNOWN_E" "drives: and the note names the id the client has for that letter"
has "$DR" "set vguid in .*drive_e/.bzvol/bzvol_id.xml to that id" "drives: the repair names the field and the file"
has "$DR" "Never delete .bzvol" "drives: and warns against deleting the stamp"
if grep -q "a279b04955a1845499e60219" <<<"$DR"; then echo "FAIL drives: the hguid must never be printed"; FAILED=$((FAILED+1)); else echo "PASS drives: the hguid is never printed"; fi
has "$DR" "\[warn\] F: .bzvol/bzvol_id.xml carries no volume id" "drives: an empty stamp is a warning"
has "$DR" "no record of a drive at F:" "drives: with no record the advice is to re-tick the drive"
has "$DR" "\[warn\] G: the client knows this drive as E:, not G:" "drives: a known id under another letter names the letter it moved from"
has "$DR" "H: .bzvol present but no bzvol_id.xml yet" "drives: a .bzvol without a stamp is not a warning"
has "$DR" "\[warn\] I: the drive is stamped for a different computer identity" "drives: a stamp for another computer identity is a warning"
has "$DR" "\[ok\] K: the client recognises this drive (id $CUR_K)" "drives: with two records for one letter, a stamp matching the current one is recognised"
if grep -q "K: the client knows this drive as K:, not K:" <<<"$DR"; then echo "FAIL drives: the same-letter contradiction is back"; FAILED=$((FAILED+1)); else echo "PASS drives: no 'known as K:, not K:' contradiction"; fi
has "$DR" "record for L: is v000000000000000000000000004" "drives: the value to restore is the record most recently seen attached"
has "$DR" "set associated_hguid in .*drive_i/.bzvol/bzvol_id.xml" "drives: with the field and file to change"
if grep -q "deadbeef\|a279b04955a1845499e60219" <<<"$DR"; then echo "FAIL drives: neither hguid may be printed"; FAILED=$((FAILED+1)); else echo "PASS drives: neither hguid is printed"; fi
# --fix: the two repairs with a known value, and the refusals. A stamp in any
# other shape than the client's is left alone, and so is an empty one.
mkdir -p "$FX/drive_j/.bzvol"; ln -sfn "$FX/drive_j" "${PFX}dosdevices/j:"
printf '<bzvolume vguid="v00aaaaaaaaaaaaaaaaaaaaaaaaa" associated_hguid="x" />\n<bzvolume vguid="v00bbbbbbbbbbbbbbbbbbbbbbbbb" associated_hguid="x" />\n' > "$FX/drive_j/.bzvol/bzvol_id.xml"
printf '<bzvolume bzVolumeGuid="%s" mountPointPathHex="4a3a5c" typeOfVolumeTwoCharCode="gm" />\n' "v00ccccccccccccccccccccccccc" >> "$VOLS"
DF="$(cd "$FX" && sh -c 'FIX=1; PREFIX="$1"; BZ="$2"; FIXED(){ echo "[fixed] $*"; }; OK(){ echo "[ok] $*"; }; WARN(){ echo "[warn] $*"; }; BAD(){ echo "[FAIL] $*"; }; NOTE(){ echo "  $*"; }; . "$3"' _ "$PFX" "$BZ" "$DROP" 2>&1)"
has "$DF" "\[fixed\] E: set vguid in the drive's stamp" "fix: a stamp from another install gets the client's id, and is reported as a repair"
has "$DF" "it was v00aaaaaaaaaaaaaaaaaaaaaaaaa and is now $KNOWN_E" "fix: with the old id and the new one"
grep -q "vguid=\"$KNOWN_E\" associated_hguid=\"a279b04955a1845499e60219\"" "$FX/drive_e/.bzvol/bzvol_id.xml" && echo "PASS fix: the file carries the new vguid and the untouched hguid" || { echo "FAIL fix: drive_e stamp not rewritten as expected"; FAILED=$((FAILED+1)); }
ls "$FX/drive_e/.bzvol/"bzvol_id.xml.bak-* >/dev/null 2>&1 && echo "PASS fix: the previous stamp is kept beside it" || { echo "FAIL fix: no backup of the stamp"; FAILED=$((FAILED+1)); }
has "$DF" "\[fixed\] I: set associated_hguid in the drive's stamp to this install's" "fix: a stamp for another identity gets this install's, and is reported as a repair"
grep -q "vguid=\"$KNOWN_I\" associated_hguid=\"a279b04955a1845499e60219\"" "$FX/drive_i/.bzvol/bzvol_id.xml" && echo "PASS fix: the file carries the new hguid and the untouched vguid" || { echo "FAIL fix: drive_i stamp not rewritten as expected"; FAILED=$((FAILED+1)); }
has "$DF" "\[warn\] F: .bzvol/bzvol_id.xml carries no volume id" "fix: an empty stamp is still only a warning"
[ ! -s "$FX/drive_f/.bzvol/bzvol_id.xml" ] && ! ls "$FX/drive_f/.bzvol/"bzvol_id.xml.bak-* >/dev/null 2>&1 && echo "PASS fix: and is not written" || { echo "FAIL fix: the empty stamp was touched"; FAILED=$((FAILED+1)); }
has "$DF" "\[FAIL\] J: could not repair" "fix: a stamp with two volume lines is refused"
[ "$(grep -c '<bzvolume ' "$FX/drive_j/.bzvol/bzvol_id.xml")" = 2 ] && echo "PASS fix: and left as it was" || { echo "FAIL fix: the malformed stamp was changed"; FAILED=$((FAILED+1)); }
if grep -q "deadbeef\|a279b04955a1845499e60219" <<<"$DF"; then echo "FAIL fix: neither hguid may be printed"; FAILED=$((FAILED+1)); else echo "PASS fix: neither hguid is printed"; fi
# The sample of the top level stops at 40 entries, and says so.
mkdir -p "$FX/drive_p"; for i in $(seq 1 45); do : > "$FX/drive_p/f$i"; done
ln -sfn "$FX/drive_p" "${PFX}dosdevices/p:"
DP="$(cd "$FX" && sh -c 'PREFIX="$1"; BZ="$2"; OK(){ echo "[ok] $*"; }; WARN(){ echo "[warn] $*"; }; BAD(){ echo "[FAIL] $*"; }; NOTE(){ echo "  $*"; }; . "$3"' _ "$PFX" "$BZ" "$DROP" 2>&1)"
has "$DP" "P: .* readable, 40 top-level entries sampled" "drives: the count is of the entries that were checked"
for L in d e f g h i j k l p; do rm -f "${PFX}dosdevices/$L:"; done

# ---- the re-run as the container user keeps the client's extra groups -----------
# id says root and setpriv prints what it was given, so this needs no root.
mkdir -p "$FX/rootbin"; printf '#!/bin/sh\necho 0\n' > "$FX/rootbin/id"; printf '#!/bin/sh\necho "$@"\n' > "$FX/rootbin/setpriv"; chmod +x "$FX/rootbin/"*
drop(){ env -u BB_DOCTOR_DROPPED PATH="$FX/rootbin:$PATH" USER_ID=99 GROUP_ID=100 SUP_GROUP_IDS="$1" sh -c 'set -u; . "$1"' doctor "$HERE/../rootfs/usr/local/lib/bb-doctor-asuser.sh" 2>&1; }
has "$(drop 5000,5001)" "^--reuid=99 --regid=100 --groups=5000,5001 -- doctor " "asuser: the groups in SUP_GROUP_IDS are kept"
has "$(drop " 5000,,0,5001,")" "[-]-groups=5000,5001 -- " "asuser: spaces, empty entries and group 0 are left out"
has "$(drop "")" "^--reuid=99 --regid=100 --clear-groups -- doctor " "asuser: without any there are none"

echo
# ---- wineserver's open files (issue #13) --------------------------------------
echo "800 40960 400" > "$FX/fds"
has "$(run)" "\[ ok \] wineserver has 800 of 40960 files open" "fds: a normal count is an ok line"
echo "5000 40960 4200" > "$FX/fds"
has "$(run)" "\[info\] wineserver has 5000 of 40960 files open, 4200 on Backup.sql" "fds: a growing Backup.sql count is named"
echo "33000 40960 31000" > "$FX/fds"
out="$(run)"
has "$out" "\[warn\] wineserver has 33000 of 40960 files open (80%)" "fds: three quarters of the limit warns"
has "$out" "31000 of them are on Backup.sql" "fds: and names the leak"
# --fix restarts bzserv and has to see it back with fewer files open. The wine
# stub does what "wine-does" says: works, stays-down, or fails without stopping.
cp "$FX/bin/wine" "$FX/wine.keep"; printf '#!/bin/sh\n:\n' > "$FX/bin/sleep"; chmod +x "$FX/bin/sleep"
cat > "$FX/bin/wine" <<EOF
#!/bin/sh
case "\$(cat "$FX/wine-does") \$2" in
    fails*) exit 1 ;;
    *stop) rm -rf "$FX/proc/100"; echo "900 40960 2" > "$FX/fds" ;;
    works*start) mkdir -p "$FX/proc/100"; printf bzserv.exe > "$FX/proc/100/cmdline" ;;
esac
EOF
leak(){ echo "$1" > "$FX/wine-does"; mkproc "bzserv.exe"; echo "33000 40960 31000" > "$FX/fds"; : > "$FX/recovery.log"; run --fix; }
out="$(leak works)"
has "$out" "fixed: restarted bzserv to release leaked file handles - wineserver now has 900 open" "fds: --fix restarts bzserv and says what is left"
grep -q "restarted bzserv" "$FX/recovery.log" && echo "PASS fds: and it is recorded" || { echo "FAIL fds: the repair was not recorded"; FAILED=$((FAILED+1)); }
out="$(leak fails)"
hasnt "$out" "fixed: restarted bzserv" "fds: a restart that did nothing is not called a repair"
has "$out" "\[FAIL\] restarting bzserv did not release the file handles - wineserver now has 33000 open" "fds: but a problem, with the count"
[ -s "$FX/recovery.log" ] && { echo "FAIL fds: a failed repair was recorded as one"; FAILED=$((FAILED+1)); } || echo "PASS fds: and nothing is recorded"
out="$(leak stays-down)"
hasnt "$out" "fixed: restarted bzserv" "fds: nor is one that left bzserv stopped"
has "$out" "\[FAIL\] bzserv did not come back" "fds: which is a problem of its own"
mv "$FX/wine.keep" "$FX/bin/wine"; rm -f "$FX/bin/sleep" "$FX/fds"

# ---- directories the scanner could not open --------------------------------
mkdir -p "$BZ/bzlogs/bzfilelist" "${PFX}dosdevices"
ln -sfn "$FX/drive_d" "${PFX}dosdevices/d:"; mkdir -p "$FX/drive_d/Senary/Joe \"Fingers\" Webster" "$FX/drive_d/Music/Father of All..."
printf '2026-10-07 13:15:29 1820 - WARNING: GetListOfFileInfosInDir (processId=1820) FindFirstFile_C failed, dirPat=D:\\Senary\\Joe "Fingers" Webster\\*, GetLastError=123\nx 1820 - FindFirstFile_C failed, dirPat=D:\\Music\\Father of All...\\*, GetLastError=3, and_a_lastError_of_3_means ERROR_PATH_NOT_FOUND\nx 1820 - FindFirstFile_C failed, dirPat=D:\\assets\\Horizontal\\*, GetLastError=5\n' > "$BZ/bzlogs/bzfilelist/bzfilelist07.log"
out="$(run)"
has "$out" "\[warn\] 2 directories the scanner cannot open, so nothing inside them is backed up" "scan: the directories still present are warned about, the removed one is not counted"
has "$out" 'D:\\Senary\\Joe "Fingers" Webster - a character Windows does not allow' "scan: the quoted name with its reason"
has "$out" 'Father of All... - trailing dots or spaces' "scan: the trailing dots with theirs"
mv "$FX/drive_d/Senary/Joe \"Fingers\" Webster" "$FX/drive_d/Senary/Joe Fingers Webster"; mv "$FX/drive_d/Music/Father of All..." "$FX/drive_d/Music/Father of All"
has "$(run)" "\[ ok \] 3 directories the scanner could not open have since been renamed, removed or made readable" "scan: after the renames the doctor reports them fixed"
# A folder the container user could not read. Root reads everything, so as root
# the doctor runs as nobody here, which is also how the drop leaves it: su-exec
# is refused then, as the stub does.
printf '#!/bin/sh\nexit 1\n' > "$FX/bin/su-exec"; chmod +x "$FX/bin/su-exec"
printf 'x 1820 - FindFirstFile_C failed, dirPat=D:\\assets\\Horizontal\\*, GetLastError=5\n' > "$BZ/bzlogs/bzfilelist/bzfilelist07.log"
mkdir -p "$FX/drive_d/assets/Horizontal"; chmod 755 "$FX"
as_user(){ if [ "$(id -u)" = 0 ]; then setpriv --reuid=65534 --regid=65534 --clear-groups -- "$@"; else "$@"; fi; }
sed "s#^\. .*/bb-record.sh.*#bb_record() { :; }#" "$FX/bb-doctor" > "$FX/bb-doctor-scan"; chmod 755 "$FX/bb-doctor-scan"
scan(){ (cd "$FX" && as_user env WINEPREFIX="$PFX" PATH="$FX/bin:$PATH" "$FX/bb-doctor-scan" 2>/dev/null); }
chmod 000 "$FX/drive_d/assets/Horizontal"
has "$(scan)" "\[warn\] 1 directory the scanner cannot open" "scan: a folder the container user cannot read is a warning"
chmod 755 "$FX/drive_d/assets/Horizontal"
has "$(scan)" "\[ ok \] 1 directory the scanner could not open have since been" "scan: and once it can, it is not"
rm -f "$FX/bin/su-exec" "$BZ/bzlogs/bzfilelist/bzfilelist07.log"
: > "$BZ/bzlogs/bzfilelist/bzfilelist08.log"
has "$(run)" "the scanner opened every directory it tried" "scan: a clean log is an ok line"

# ---- the config drop-in: the config directory reached through a mapped pool ----
# Same directory, two mounts: a bind of a path inside the pool as /config and the
# pool itself as Y:. Resolved paths differ, but device and inode do not.
CDROP="$HERE/../rootfs/usr/local/lib/bb-doctor-config.sh"
mkdir -p "$FX/pool/appdata/Backblaze64/wine" "$FX/pool/other"
CF="$(env PATH="$FX/bin:$PATH" sh -c 'eval "$(sed -n "/_cfg_find_config_in()/,/^    _cfg_config_dir=/p" "$1" | sed "\$d")"; _cfg_find_config_in "$2" "$(stat -c %d:%i "$3")"' _ "$CDROP" "$FX/pool" "$FX/pool/appdata/Backblaze64")"
[ "$CF" = "$FX/pool/appdata/Backblaze64" ] && echo "PASS config: the config directory is found under the pool by inode" || { echo "FAIL config: got '$CF'"; FAILED=$((FAILED+1)); }
CF="$(env PATH="$FX/bin:$PATH" sh -c 'eval "$(sed -n "/_cfg_find_config_in()/,/^    _cfg_config_dir=/p" "$1" | sed "\$d")"; _cfg_find_config_in "$2" "$(stat -c %d:%i "$3")"' _ "$CDROP" "$FX/pool/other" "$FX/pool/appdata/Backblaze64")"
[ -z "$CF" ] && echo "PASS config: and not under a drive that does not hold it" || { echo "FAIL config: found '$CF' under the wrong root"; FAILED=$((FAILED+1)); }

# ---- the config drop-in: what the client says about its licence and freeze ------
# wine answers each query from a file named for the last part of its path.
CPFX="$FX/cfg/wine/"; CBZ="${CPFX}dosdevices/c:/ProgramData/Backblaze/bzdata"; CBB="${CPFX}drive_c/Program Files/Backblaze"
mkdir -p "$CBZ/bzreports" "$CBB" "$FX/cfgbin" "$FX/ans"
cat > "$FX/cfgbin/wine" <<EOF
#!/bin/sh
echo "\$4" >> "$FX/cfg/asked"
[ -f "$FX/ans/hang" ] && { setsid sleep 6 & sleep 6; }
cat "$FX/ans/\${4##*/}" 2>/dev/null
EOF
chmod +x "$FX/cfgbin/wine"
cfg(){ rm -f "$FX/cfg/asked"; env CONFIG_DIR="$FX/cfg" PATH="$FX/cfgbin:$FX/bin:$PATH" sh -c 'PREFIX="$1"; BZ="$2"; BBDIR="$3"; OK(){ echo "[ok] $*"; }; WARN(){ echo "[warn] $*"; }; BAD(){ echo "[FAIL] $*"; }; NOTE(){ echo "  $*"; }; . "$4"' _ "$CPFX" "$CBZ" "$CBB" "$CDROP" 2>&1; }
hasnt(){ if grep -q "$2" <<<"$1"; then echo "FAIL $3 (found '$2')"; FAILED=$((FAILED+1)); else echo "PASS $3"; fi; }
OUT="$(cfg)"
has "$OUT" "the client is not installed yet" "settings: no client yet is said as such"
: > "$CBB/bzserv.exe"
has "$(cfg)" "bzcli is not in this image" "settings: a client without bzcli still says that"
: > "$CBB/bzcli.exe"

# As answered by a client installed and never signed in to (2026-12-23).
echo null > "$FX/ans/license"; echo null > "$FX/ans/installation"; echo '{}' > "$FX/ans/settings"
printf '{\n  "installed": false\n}\n' > "$FX/ans/status"
OUT="$(cfg)"
[ "$(grep -c "not signed in yet" <<<"$OUT")" = 1 ] && echo "PASS settings: not signed in is said once" || { echo "FAIL settings: not signed in is not said once"; FAILED=$((FAILED+1)); }
hasnt "$OUT" "\[FAIL\]" "settings: and nothing is reported as failed"
hasnt "$OUT" "licence\|frozen\|encryption" "settings: nor any licence, freeze or encryption verdict given"
# A client that has been signed in and lost its account file. A restart does not
# bring the installer back for it, so it is not told that.
mkdir -p "$CBZ/bzreports"; echo 10.0.1.1069 > "$CBZ/bzreports/bzserv_version.txt"
OUT="$(cfg)"
has "$OUT" "\[FAIL\] the client reports no backup account" "settings: an account lost after sign-in is a problem"
hasnt "$OUT" "not signed in yet\|licence\|frozen" "settings: and is not called a new client, or frozen"
rm -f "$CBZ/bzreports/bzserv_version.txt"

echo '<bzinfo/>' > "$CBZ/bzinfo.xml"
printf '{\n  "status": "billing_active",\n  "renewal_failure": "none"\n}\n' > "$FX/ans/license"
printf '{\n  "has_pek": false\n}\n' > "$FX/ans/installation"
printf '{\n  "installed": true,\n  "safety_freeze": "not_frozen"\n}\n' > "$FX/ans/status"
OUT="$(cfg)"
has "$OUT" "\[ok\] the licence is active" "settings: a signed-in client gets its licence line"
has "$OUT" "\[ok\] backup is not safety-frozen" "settings: and its freeze line"
has "$OUT" "no private encryption key is set" "settings: and its encryption line"
hasnt "$OUT" "not signed in" "settings: and is not called signed out"
printf '{\n  "installed": true,\n  "safety_freeze": "frozen"\n}\n' > "$FX/ans/status"
has "$(cfg)" "\[FAIL\] Backblaze has safety-frozen this backup" "settings: a freeze the client reports is a problem"
printf '{\n  "installed": true\n}\n' > "$FX/ans/status"
OUT="$(cfg)"
has "$OUT" "\[warn\] the client did not say whether Backblaze has safety-frozen" "settings: no freeze value is a warning"
hasnt "$OUT" "\[FAIL\]" "settings: and not a freeze"

# A hung Wine: one time-out, one warning, no more calls. What a hung call leaves
# running holds its output open, and the doctor must not wait for that either.
if REAL_TIMEOUT="$(command -v timeout)"; then
    printf '#!/bin/sh\nshift 3\nexec "%s" -k 1 1 "$@"\n' "$REAL_TIMEOUT" > "$FX/cfgbin/timeout"; chmod +x "$FX/cfgbin/timeout"
    touch "$FX/ans/hang"; T0=$(date +%s); OUT="$(cfg)"; T1=$(date +%s); rm -f "$FX/ans/hang" "$FX/cfgbin/timeout"
    [ "$(wc -l < "$FX/cfg/asked" | tr -d ' ')" = 1 ] && echo "PASS settings: a hung Wine is asked once" || { echo "FAIL settings: a hung Wine was asked $(wc -l < "$FX/cfg/asked") times"; FAILED=$((FAILED+1)); }
    [ $((T1 - T0)) -lt 5 ] && echo "PASS settings: and does not hold the doctor up" || { echo "FAIL settings: a hung Wine held the doctor up for $((T1 - T0))s"; FAILED=$((FAILED+1)); }
    [ "$(grep -c "\[warn\]" <<<"$OUT")" = 1 ] && has "$OUT" "did not answer within 45 seconds" "settings: with one warning" || { echo "FAIL settings: a hung Wine did not give one warning"; FAILED=$((FAILED+1)); }
fi
rm -rf "$FX/cfg" "$FX/cfgbin" "$FX/ans"

# ---- the drives drop-in: folders that are separate filesystems -----------------
# A ZFS pool mapped at its root: every share is a separate dataset, and the
# client does not cross mount points. Device numbers come from a .fakedev file
# here, since a test cannot mount anything.
mkdrive m ""; mkdir -p "$FX/drive_m/FozStore" "$FX/drive_m/appdata"
echo 5 > "$FX/drive_m/.fakedev"; echo 7 > "$FX/drive_m/FozStore/.fakedev"; echo 8 > "$FX/drive_m/appdata/.fakedev"
mkdrive n ""; mkdir -p "$FX/drive_n/media" "$FX/drive_n/backups"
echo 5 > "$FX/drive_n/.fakedev"; echo 5 > "$FX/drive_n/media/.fakedev"; echo 9 > "$FX/drive_n/backups/.fakedev"
DRM="$(cd "$FX" && sh -c 'PREFIX="$1"; BZ="$2"; OK(){ echo "[ok] $*"; }; WARN(){ echo "[warn] $*"; }; BAD(){ echo "[FAIL] $*"; }; NOTE(){ echo "  $*"; }; sed "s#^_dev() {.*#_dev() { cat \"\$1/.fakedev\" 2>/dev/null; }#" "$3" > "$4"; . "$4"' _ "$PFX" "$BZ" "$DROP" "$FX/drives-fakedev.sh" 2>&1)"
has "$DRM" "M: every folder under .* is a separate filesystem, so the client backs up nothing on this drive: FozStore appdata\|M: every folder under .* is a separate filesystem, so the client backs up nothing on this drive: appdata FozStore" "mounts: a pool of datasets mapped at its root fails"
has "$DRM" "N: 1 folder(s) under .* are separate filesystems and the client skips them: backups" "mounts: one dataset among ordinary folders is a warning"
has "$DRM" "Map each one as a drive of its own\|map each one as a drive of its own" "mounts: with the fix"
grep -q "D: .*separate filesystem" <<<"$DRM" && { echo "FAIL mounts: a drive with no mounts was flagged"; FAILED=$((FAILED+1)); } || echo "PASS mounts: a drive with no mounts is not flagged"

# ---- datasets as folders (MOUNTPOINTS_AS_DIRS, beta) ---------------------------
# The helper startapp.sh and the doctor share: the Settings store wins, the
# variable decides without one, and the value is what the patched Wine reads.
MPLIB="$HERE/../rootfs/usr/local/lib/bb-mountpoints.sh"
MPSTORE="$FX/mountpoints.json"; MPAPPLIED="$FX/mountpoints-applied"
mpval(){ env MOUNTPOINTS_AS_DIRS="$1" BB_MOUNTPOINTS_STORE="$MPSTORE" sh -c '. "$1"; bb_mountpoints_value' _ "$MPLIB"; }
mpis(){ [ "$2" = "$3" ] && echo "PASS mountpoints: $1" || { echo "FAIL mountpoints: $1 (got '$2', want '$3')"; FAILED=$((FAILED+1)); }; }
rm -f "$MPSTORE"
mpis "unset is off" "$(mpval "")" ""
mpis "false is off" "$(mpval false)" ""
mpis "all is every drive" "$(mpval all)" "1"
mpis "true is every drive" "$(mpval TRUE)" "1"
mpis "letters are normalised" "$(mpval "E:, d:,e")" "de"
mpis "A: to C: are never candidates" "$(mpval "a,c,z")" "z"
for v in on On enabled yes 1 '"all"'; do mpis "'$v' is every drive" "$(mpval "$v")" "1"; done
for v in off OFF disabled no none 0; do mpis "'$v' is off" "$(mpval "$v")" ""; done
for v in de "d e" "d;e" " D:, E: " '"d,e"' "'D,E'"; do mpis "'$v' is D: and E:" "$(mpval "$v")" "de"; done
# A word used to be read as the drive letters in it.
for v in enable every never ed d/e '*' 2; do mpis "'$v' is not understood, so it is off" "$(mpval "$v")" ""; done
mpignored(){ env MOUNTPOINTS_AS_DIRS="$1" BB_MOUNTPOINTS_STORE="$MPSTORE" sh -c '. "$1"; bb_mountpoints_ignored && echo yes || echo no' _ "$MPLIB"; }
mpis "a word it does not know can be reported" "$(mpignored every)" yes
mpis "and nothing it knows is" "$(for v in "" all on off none d "d,e"; do mpignored "$v"; done | sort -u)" no
echo '{"drives": "n"}' > "$MPSTORE"
mpis "the stored choice wins over the variable" "$(mpval all)" "n"
mpis "and with one stored, an unknown word in the variable does not matter" "$(mpignored every)" no
echo '{"drives": ""}' > "$MPSTORE"
mpis "a stored empty choice is no drives, whatever the variable says" "$(mpval all)" ""
rm -f "$MPSTORE"
covers(){ sh -c '. "$1"; bb_mountpoints_covers "$2" "$3"' _ "$MPLIB" "$2" "$3" && r=yes || r=no; mpis "$1" "$r" "$4"; }
covers "1 covers any drive" 1 M yes
covers "letters cover their own drive, either case" de E yes
covers "and not another" de M no
covers "empty covers nothing" "" D no

# The drives check with the helper present. $1 is the variable, $2 the value
# startapp.sh applied (unset for no file).
drm_mp(){
    rm -f "$MPAPPLIED"; [ "${2+set}" = set ] && printf '%s\n' "$2" > "$MPAPPLIED"
    (cd "$FX" && env MOUNTPOINTS_AS_DIRS="$1" BB_MOUNTPOINTS_LIB="$MPLIB" BB_MOUNTPOINTS_STORE="$MPSTORE" BB_MOUNTPOINTS_APPLIED="$MPAPPLIED" \
        BB_WS_LIB="$HERE/../rootfs/usr/local/lib/bb-wine-switches.sh" BB_WS_REGISTRY="$HERE/../rootfs/usr/local/share/bb64/wine-switches.tsv" BB_WS_MANIFEST="$MPMAN" \
        sh -c 'PREFIX="$1"; BZ="$2"; OK(){ echo "[ok] $*"; }; WARN(){ echo "[warn] $*"; }; BAD(){ echo "[FAIL] $*"; }; NOTE(){ echo "  $*"; }; . "$3"' _ "$PFX" "$BZ" "$FX/drives-fakedev.sh" 2>&1)
}
MPMAN="$FX/bb64-patches"; echo "applied wine-mountpoint-dirs builtin" > "$MPMAN"
DRM="$(drm_mp "")"
has "$DRM" "Or turn on \"Datasets as folders\" for M:" "datasets: on the patched Wine with the setting off, the doctor offers it"
mv "$MPMAN" "$MPMAN.off"
DRM="$(drm_mp "")"
has "$DRM" "Or use the latest-patched tag" "datasets: on WineHQ's Wine it points at latest-patched instead"
grep -q "Or turn on" <<<"$DRM" && { echo "FAIL datasets: offered the setting on WineHQ's Wine"; FAILED=$((FAILED+1)); } || echo "PASS datasets: and does not offer the setting there"
mv "$MPMAN.off" "$MPMAN"
DRM="$(drm_mp m)"
has "$DRM" "\[ok\] M: 2 folder(s) under .* are separate filesystems, included because mount points show as folders" "datasets: on for M:, the pool's datasets are reported as included"
grep -q "\[FAIL\] M:" <<<"$DRM" && { echo "FAIL datasets: M: still fails with the setting on"; FAILED=$((FAILED+1)); } || echo "PASS datasets: and M: no longer fails"
has "$DRM" "\[warn\] N: 1 folder(s) under .* are separate filesystems and the client skips them" "datasets: a drive not named is still warned about"
DRM="$(drm_mp all)"
has "$DRM" "\[ok\] N: 1 folder(s) .* included" "datasets: all covers every drive"
ln -sfn "$FX/drive_m/appdata" "${PFX}dosdevices/o:"
DRM="$(drm_mp all)"
has "$DRM" "\[warn\] M: O: (.*/drive_m/appdata) is inside this drive, so its files are backed up twice" "datasets: a drive mapped inside an included one is a double backup"
rm -f "${PFX}dosdevices/o:"
echo '{"drives": "n"}' > "$MPSTORE"
DRM="$(drm_mp all)"
has "$DRM" "\[FAIL\] M: every folder" "datasets: the Settings choice overrides the variable (M: off)"
has "$DRM" "\[ok\] N: .* included" "datasets: and N: on"
rm -f "$MPSTORE"
DRM="$(drm_mp m "")"
has "$DRM" "\[FAIL\] M: every folder" "datasets: turned on but not yet applied, the running client still skips them"
has "$DRM" "takes effect at the next container restart" "datasets: and the doctor says a restart applies it"
DRM="$(drm_mp "" m)"
has "$DRM" "\[ok\] M: .* included" "datasets: turned off but still applied, they are still included"
has "$DRM" "from the next container restart the client skips these again" "datasets: and the doctor says so"
rm -f "$MPAPPLIED"

rm -rf "$FX/drive_m" "$FX/drive_n" "${PFX}dosdevices/m:" "${PFX}dosdevices/n:"

# ---- the Wine checks: an older Wine than the prefix has seen, and the token -----
# Both read files startapp.sh writes: the Wine running now and the newest that
# has run the prefix, and the switch values the running Wine was started with.
WSLIB="$HERE/../rootfs/usr/local/lib/bb-wine-switches.sh"
mkdir -p "$PFX/drive_c/Program Files/Backblaze"; : > "$PFX/drive_c/Program Files/Backblaze/bzserv.exe"
mkdir -p "$BZ/bzreports"; echo "10.0.3.1075" > "$BZ/bzreports/bzserv_version.txt"
echo wine-11.0 > "$FX/wine-now"; echo wine-11.19 > "$FX/wine-high"
wsrun(){ run_env=(BB_WS_LIB="$WSLIB" BB_WS_WINE_NOW="$FX/wine-now" BB_WS_WINE_HIGH="$FX/wine-high" BB_WS_APPLIED="$FX/ws-applied"); env "${run_env[@]}" WINEPREFIX="$PFX" PATH="$FX/bin:$PATH" "$FX/bb-doctor" 2>/dev/null; }
echo "WINE_SERVICE_TOKEN=0" > "$FX/ws-applied"
OUT="$(wsrun)"
has "$OUT" "this prefix was last updated by wine-11.19, newer than the wine-11.0 running now" "wine: an older Wine than the prefix has seen is a warning"
has "$OUT" "go back to the image with wine-11.19\\. Do not restore an older copy of /config" "wine: and it does not send anyone to an older copy of /config"
has "$OUT" "service token is off and client 10.0.3.1075 needs it" "token: off with a client that needs it is a problem"
has "$OUT" "BACKBLAZE_VERSION=10.0.1.1069" "token: and names the pin that works without it"
echo wine-11.19 > "$FX/wine-now"; echo "WINE_SERVICE_TOKEN=1" > "$FX/ws-applied"
OUT="$(wsrun)"
has "$OUT" "\\[ok\\] Wine wine-11.19\\|Wine wine-11.19" "wine: the same Wine is an ok line"
has "$OUT" "service token on" "token: on is an ok line"
echo "10.0.1.1069" > "$BZ/bzreports/bzserv_version.txt"; echo "WINE_SERVICE_TOKEN=0" > "$FX/ws-applied"
OUT="$(wsrun)"
grep -q "service token is off and client" <<<"$OUT" && { echo "FAIL token: flagged with 10.0.1.1069 installed"; FAILED=$((FAILED+1)); } || echo "PASS token: off with 10.0.1.1069 installed is not flagged"
rm -f "$FX/ws-applied"
OUT="$(wsrun)"
grep -q "service token" <<<"$OUT" && { echo "FAIL token: mentioned with no switches applied (WineHQ's Wine)"; FAILED=$((FAILED+1)); } || echo "PASS token: not mentioned on WineHQ's Wine"
rm -f "$BZ/bzreports/bzserv_version.txt" "$FX/wine-now" "$FX/wine-high"

# ---- a drive-stamp repair is counted and recorded like any other -----------------
mkdrive e "v00aaaaaaaaaaaaaaaaaaaaaaaaa"; : > "$FX/recovery.log"
sed "s#^\[ -r .*/bb-doctor-drives.sh.*#. $DROP#" "$FX/bb-doctor" > "$FX/bb-doctor-drives"; chmod +x "$FX/bb-doctor-drives"
mkdir -p "$PFX/drive_c/windows"; rm -rf "$PFX/drive_c/windows/system32" "$PFX/drive_c/windows/syswow64"
out="$(env WINEPREFIX="$PFX" PATH="$FX/bin:$PATH" "$FX/bb-doctor-drives" --fix 2>/dev/null)"
has "$out" "problem(s), 1 fixed$" "fix: a drive-stamp repair is counted in the summary"
grep -q "	doctor	E: set vguid" "$FX/recovery.log" && echo "PASS fix: and is in the recovery log" || { echo "FAIL fix: the drive-stamp repair was not recorded"; FAILED=$((FAILED+1)); }
rm -f "${PFX}dosdevices/e:"

# ---- the control panel's images ---------------------------------------------------
# startapp.sh copies each image to the name the client's programs ask for, and the
# doctor has to look for the same ones. It used to work the names out from the
# files on disk, and told a sound install that two were missing.
BBD="$PFX/drive_c/Program Files/Backblaze"
printf 'MZ\0windows-cloud-4x.gif\0windows-computer-4x_dm.gif\0bzbui_skin_bg-4x.gif\0' > "$BBD/bzbui.exe"
for f in windows_cloud_4x windows_computer_4x_dm bzbui_skin_bg_4x unused_art_4x; do echo "$f" > "$BBD/$f.gif"; done
images(){ (cd "$BBD" && ls | grep -e '-4x' | tr '\n' ' '); }
WANTED="bzbui_skin_bg-4x.gif windows-cloud-4x.gif windows-computer-4x_dm.gif "
has "$(run)" "3 skin alias(es) missing" "images: the ones the client asks for and lacks are counted"
( WINEPREFIX="$PFX"; eval "$(awk '/^create_skin_aliases\(\)/{on=1} on{print} on && /^}/{exit}' "$HERE/../rootfs/startapp.sh")"; create_skin_aliases )
[ "$(images)" = "$WANTED" ] && echo "PASS images: the start-up script makes those three" || { echo "FAIL images: the start-up script made: $(images)"; FAILED=$((FAILED+1)); }
has "$(run)" "\[ ok \] control panel skin aliases present" "images: and then the doctor finds none missing"
rm -f "$BBD"/*-4x*.gif
has "$(run --fix)" "fixed: recreated 3 skin alias(es)" "images: --fix makes them"
[ "$(images)" = "$WANTED" ] && echo "PASS images: the same three, and no others" || { echo "FAIL images: --fix made: $(images)"; FAILED=$((FAILED+1)); }

echo "$FAILED failures"
exit $(( FAILED > 0 ? 1 : 0 ))
