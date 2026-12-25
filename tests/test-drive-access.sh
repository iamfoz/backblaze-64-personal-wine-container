#!/usr/bin/env bash
# Drives mounted read-only, with only their .bzvol folder writable.
#
# Three parts share one check, rootfs/usr/local/lib/bb-drive-access.sh: the root
# script that gives a new .bzvol to the client's user, the start-up log and
# bb-doctor. The property that matters most is the root script's: it changes the
# owner of an empty folder that belongs to root, and of nothing else, because a
# .bzvol with something in it is a drive's identity.
#
# A test cannot mount anything, so the mount table is a file. Permission checks
# pass for root whatever the mode, so as root they run as nobody instead.
#
# Run:  bash tests/test-drive-access.sh
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOTFS="$HERE/../rootfs"
# Without this the paths below would start at /, so stop here if it is not made.
FX="$(mktemp -d)" && [ -d "$FX" ] || { echo "cannot make a temporary folder" >&2; exit 1; }
trap 'chmod -R u+w "$FX"; rm -rf "$FX"' EXIT
chmod 755 "$FX"
FAILED=0
is(){ if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (got '$2', want '$3')"; FAILED=$((FAILED+1)); fi; }
has(){ if grep -qF -- "$2" <<<"$1"; then echo "PASS $3"; else echo "FAIL $3 (missing '$2')"; FAILED=$((FAILED+1)); fi; }
hasnt(){ if grep -qF -- "$2" <<<"$1"; then echo "FAIL $3 (found '$2')"; FAILED=$((FAILED+1)); else echo "PASS $3"; fi; }
as_user(){ if [ "$(id -u)" = 0 ]; then setpriv --reuid=65534 --regid=65534 --clear-groups -- "$@"; else "$@"; fi; }
cp "$ROOTFS/usr/local/lib/bb-drive-access.sh" "$ROOTFS/usr/local/lib/bb-doctor-drives.sh" "$FX/"
LIB="$FX/bb-drive-access.sh"

# ---- the mount table ------------------------------------------------------------
cat > "$FX/table" <<'EOT'
overlay / overlay rw,relatime,lowerdir=/a:/b 0 0
/dev/sda1 /drive_d ext4 rw,relatime,errors=remount-ro 0 0
shfs /drive_e fuse.shfs ro,nosuid,nodev 0 0
shfs /drive_e/.bzvol fuse.shfs rw,nosuid,nodev 0 0
/dev/sda1 /drive_f ext4 rw,relatime 0 0
/dev/sdb1 /drive_f ext4 relatime,ro 0 0
EOT
mode(){ BB_MOUNTS_FILE="${2:-$FX/table}" sh -c '. "$1"; bb_drive_mount_mode "$2"' _ "$LIB" "$1"; }
is "table: a drive mounted read-write" "$(mode /drive_d)" rw
is "table: a drive mounted read-only" "$(mode /drive_e)" ro
is "table: .bzvol mounted read-write on top of it" "$(mode /drive_e/.bzvol)" rw
is "table: any other folder on it follows the drive" "$(mode /drive_e/photos)" ro
is "table: a folder whose name only starts the same does not" "$(mode /drive_e2)" rw
is "table: of two mounts on one folder the later counts" "$(mode /drive_f)" ro

cat > "$FX/pool" <<'EOT'
tank /drive_d zfs ro 0 0
tank/photos /drive_d/photos zfs rw,xattr 0 0
tank/films /drive_d/films zfs ro,xattr 0 0
tank/tv /drive_d/tv\040shows zfs rw,xattr 0 0
tank/music /drive_d/music zfs rw,xattr 0 0
tank/music /drive_d/music zfs ro,xattr 0 0
tank /drive_d/.bzvol zfs rw 0 0
tank/other /drive_d2/other zfs rw 0 0
EOT
inside(){ BB_MOUNTS_FILE="$FX/pool" sh -c '. "$1"; bb_drive_writable_inside "$2"' _ "$LIB" "$1" | tr '\n' ' '; }
is "table: datasets left writable inside a read-only drive are found, and nothing else" "$(inside /drive_d)" "photos tv shows "

# The table writes a space in a path as \040, and a backslash as \134.
cat > "$FX/spaces" <<'EOT'
overlay / overlay rw 0 0
/dev/sdc1 /mnt/my\040disk ext4 ro 0 0
/dev/sdc2 /mnt/my\040disk/.bzvol ext4 rw 0 0
/dev/sdc3 /mnt/my\040disk/sub\040folder ext4 rw 0 0
/dev/sdd1 /mnt/back\134040slash ext4 ro 0 0
EOT
is "table: a drive with a space in its path" "$(mode "/mnt/my disk" "$FX/spaces")" ro
is "table: and its .bzvol" "$(mode "/mnt/my disk/.bzvol" "$FX/spaces")" rw
is "table: a drive with a backslash in its path" "$(mode '/mnt/back\040slash' "$FX/spaces")" ro
is "table: a folder left writable inside one with a space" "$(BB_MOUNTS_FILE="$FX/spaces" sh -c '. "$1"; bb_drive_writable_inside "$2"' _ "$LIB" "/mnt/my disk")" "sub folder"

# ---- the drives -------------------------------------------------------------------
# d ordinary, new          e read-only with .bzvol       f read-only, no .bzvol
# g read-only, old .bzvol  h .bzvol owned by another     i root owned by another
# j ordinary, set up       k read-only, .bzvol owned by another
mkdir -p "$FX"/drive_{d,e,f,g,h,i,j,k} "$FX"/drive_{e,g,h,j,k}/.bzvol
chmod 777 "$FX"/drive_{d,e,f,g,h,j,k} "$FX"/drive_{e,g,j}/.bzvol
chmod 555 "$FX/drive_i" "$FX"/drive_{h,k}/.bzvol
{
    echo "overlay / overlay rw,relatime 0 0"
    for x in d h i j; do echo "/dev/sda1 $FX/drive_$x ext4 rw,relatime 0 0"; done
    for x in e f g k; do echo "/dev/sda1 $FX/drive_$x ext4 ro,relatime 0 0"; done
    for x in e k; do echo "/dev/sda1 $FX/drive_$x/.bzvol ext4 rw,relatime 0 0"; done
} > "$FX/mounts"
access(){ as_user env BB_MOUNTS_FILE="${2:-$FX/mounts}" sh -c '. "$1"; bb_drive_access "$2"' _ "$LIB" "$FX/drive_$1"; }
is "access: an ordinary new drive" "$(access d)" open
is "access: an ordinary drive that is set up" "$(access j)" open
is "access: read-only with .bzvol mounted on top" "$(access e)" protected
is "access: read-only with no .bzvol" "$(access f)" read-only
is "access: read-only with its own .bzvol, so that is read-only too" "$(access g)" read-only
is "access: .bzvol that belongs to someone else" "$(access h)" denied
is "access: a new drive whose top folder belongs to someone else" "$(access i)" denied
is "access: read-only, and the .bzvol on top belongs to someone else" "$(access k)" denied
is "access: with no mount table the owner and mode still decide" "$(access j "$FX/none") $(access h "$FX/none")" "open denied"

# ---- the root script: who gets a new .bzvol ------------------------------------------
# It runs against its own folders, with stand-ins for stat, which gives the owner
# recorded beside each folder, and for chown, which records what it was asked.
mkdir -p "$FX/bin" "$FX/root"
sed -e "s#/drive_#$FX/root/drive_#g" -e "s#/usr/local/lib/bb-drive-access.sh#$LIB#g" \
    "$ROOTFS/etc/cont-init.d/86-bzvol-owner.sh" > "$FX/owner.sh"
printf '#!/bin/sh\ncat "${3%%/.bzvol}/owner" 2>/dev/null || echo 0\n' > "$FX/bin/stat"
printf '#!/bin/sh\n[ -z "${CHOWN_FAILS:-}" ] || exit 1\necho "$1 $(basename "$(dirname "$2")")" >> "%s"\n' "$FX/chowned" > "$FX/bin/chown"
chmod 755 "$FX/bin/stat" "$FX/bin/chown"
mkdir -p "$FX"/root/drive_{d,e,f,g,h}/.bzvol "$FX/root/drive_i" "$FX/root/elsewhere"
: > "$FX/root/drive_e/.bzvol/bzvol_id.xml"        # e has an identity in it
echo 1000 > "$FX/root/drive_f/owner"              # f belongs to the user already
ln -s "$FX/root/elsewhere" "$FX/root/drive_i/.bzvol"
{
    echo "overlay / overlay rw 0 0"
    for x in d e f h i; do echo "a $FX/root/drive_$x ext4 ro 0 0"; echo "a $FX/root/drive_$x/.bzvol ext4 rw 0 0"; done
    echo "a $FX/root/drive_g ext4 ro 0 0"         # g has nothing mounted on top
} > "$FX/root-mounts"
owner(){ rm -f "$FX/chowned"; env -i PATH="$FX/bin:$PATH" BB_MOUNTS_FILE="$FX/root-mounts" "$@" sh "$FX/owner.sh" > "$FX/said" 2>&1; echo "$?" > "$FX/code"; cat "$FX/chowned" 2>/dev/null | tr '\n' ' '; }
is "owner: empty folders that belong to root are given to the user, and no others" \
   "$(owner USER_ID=99 GROUP_ID=100)" "99:100 drive_d 99:100 drive_h "
has "$(cat "$FX/said")" "drive_d/.bzvol is new and empty: given to user 99" "owner: and the log says so"
is "owner: without a group the user's number is used" "$(owner USER_ID=1000)" "1000:1000 drive_d 1000:1000 drive_h "
is "owner: a container that runs as root changes nothing" "$(owner USER_ID=0 GROUP_ID=0)" ""
is "owner: nor does one with no user, or one that is not a number" "$(owner)$(owner USER_ID=app)" ""
is "owner: a refused change gives nothing away" "$(owner USER_ID=99 CHOWN_FAILS=1)" ""
is "owner: does not stop the container" "$(cat "$FX/code")" 0
has "$(cat "$FX/said")" "WARNING: $FX/root/drive_d/.bzvol belongs to root" "owner: and is logged as a warning"
sed "s#$LIB#$FX/none#g" "$FX/owner.sh" > "$FX/owner-alone.sh"
env -i PATH="$FX/bin:$PATH" USER_ID=99 sh "$FX/owner-alone.sh" >/dev/null 2>&1
is "owner: nor does a missing check" "$?" 0
[ -x "$ROOTFS/etc/cont-init.d/86-bzvol-owner.sh" ] && echo "PASS owner: the script is executable, or the base image ignores it" \
    || { echo "FAIL owner: the script is not executable"; FAILED=$((FAILED+1)); }

# ---- the start-up log ---------------------------------------------------------------
awk '/^# Say which drives are protected/{on=1} on{print} on && /^fi$/{exit}' "$ROOTFS/startapp.sh" \
    | sed -e "s#/usr/local/lib/bb-drive-access.sh#$LIB#g" -e "s#\"/drive_#\"$FX/drive_#g" > "$FX/block.sh"
grep -q bb_drive_access "$FX/block.sh" || { echo "FAIL could not find the drive block in startapp.sh"; FAILED=$((FAILED+1)); }
LOGGED="$(as_user env BB_MOUNTS_FILE="$FX/mounts" bash -c 'log_message(){ echo "$1"; }; . "$1"' _ "$FX/block.sh" 2>&1)"
has "$LOGGED" "DRIVE: E: is mounted read-only, with a .bzvol folder that Backblaze can write to" "start-up: a protected drive is logged as one"
has "$LOGGED" "DRIVE: F: is read-only and has no .bzvol folder that Backblaze can write to" "start-up: a read-only drive with nowhere to write is named"
has "$LOGGED" "-v <host folder>/.bzvol:/drive_f/.bzvol" "start-up: with the mount that is missing"
has "$LOGGED" "DRIVE: H: user $(as_user id -u) cannot write to /drive_h/.bzvol" "start-up: so is a .bzvol that belongs to someone else"
hasnt "$LOGGED" "DRIVE: D:" "start-up: an ordinary drive needs no line"
hasnt "$LOGGED" "DRIVE: J:" "start-up: nor does one that is set up"
TRACED="$(as_user env BB_MOUNTS_FILE="$FX/mounts" bash -c 'log_message(){ :; }; set -x; . "$1"' _ "$FX/block.sh" 2>&1)"
hasnt "$TRACED" "awk" "start-up: the check itself stays out of the traced log"

# Z: is Wine's own link to the container's files, so a folder mounted there is
# logged and Z: is left as it is.
awk '/^for x in [{]d[.][.]z[}]; do/{on=1} /^# Say which drives are protected/{exit} on{print}' "$ROOTFS/startapp.sh" \
    | sed -e "s#\"/drive_#\"$FX/zed/drive_#g" > "$FX/map.sh"
grep -q "ln -s" "$FX/map.sh" || { echo "FAIL could not find the mapping block in startapp.sh"; FAILED=$((FAILED+1)); }
mapped(){ env WINEPREFIX="$FX/zed/" bash -c 'log_message(){ echo "$1"; }; . "$1"' _ "$FX/map.sh" 2>&1; }
mkdir -p "$FX/zed/dosdevices" "$FX/zed/drive_d"; ln -s / "$FX/zed/dosdevices/z:"
hasnt "$(mapped)" "drive_z" "start-up: nothing about Z: when nothing is mounted there"
mkdir "$FX/zed/drive_z"
has "$(mapped)" "DRIVE: /drive_z is not mapped, because Wine uses Z: for the container's own files" "start-up: a folder mounted at /drive_z is logged as not mapped"
is "start-up: Z: still points at the container, and D: is mapped" "$(readlink "$FX/zed/dosdevices/z:") $(readlink "$FX/zed/dosdevices/d:")" "/ $FX/zed/drive_d/"
ln -sfn "$FX/zed/drive_z" "$FX/zed/dosdevices/z:"
hasnt "$(mapped)" "not mapped" "start-up: nor is it logged when Z: was pointed at it by hand"

# ---- bb-doctor ------------------------------------------------------------------------
mkdir -p "$FX/wine/dosdevices" "$FX/bz"
for x in d e f g h i j k; do ln -s "$FX/drive_$x" "$FX/wine/dosdevices/$x:"; done
DOC="$(cd "$FX" && as_user env BB_DRIVE_ACCESS_LIB="$LIB" BB_MOUNTS_FILE="$FX/mounts" sh -c 'PREFIX="$1"; BZ="$2"; FIX=0; OK(){ echo "[ok] $*"; }; WARN(){ echo "[warn] $*"; }; BAD(){ echo "[FAIL] $*"; }; NOTE(){ echo "  $*"; }; . "$3"' _ "$FX/wine/" "$FX/bz" "$FX/bb-doctor-drives.sh" 2>&1)"
ME="$(as_user id -u):$(as_user id -g)"
has "$DOC" "[ok] E: read-only to this container, apart from the .bzvol folder the client writes to" "doctor: a protected drive is ok"
has "$DOC" "[FAIL] F: is mounted read-only, with no .bzvol folder that the client can write to" "doctor: a read-only drive with nowhere to write fails"
has "$DOC" "-v <host folder>/.bzvol:$FX/drive_f/.bzvol" "doctor: with the mount that is missing"
has "$DOC" "[FAIL] G: is mounted read-only" "doctor: so does one whose .bzvol is read-only with it"
has "$DOC" "[FAIL] H: user ${ME%:*} cannot write to $FX/drive_h/.bzvol" "doctor: a .bzvol that belongs to someone else fails"
has "$DOC" "chown -R $ME '<host folder>/.bzvol'" "doctor: with the repair, for that folder only"
has "$DOC" "[FAIL] I: user ${ME%:*} cannot create a .bzvol folder in $FX/drive_i" "doctor: a new drive the client cannot write to fails"
has "$DOC" "[FAIL] K: user ${ME%:*} cannot write to $FX/drive_k/.bzvol" "doctor: the owner is what matters when .bzvol is mounted on top"
has "$DOC" "D: no .bzvol yet. The client has not taken ownership of this drive" "doctor: an ordinary new drive is only waiting for the client"
hasnt "$DOC" "F: no .bzvol yet" "doctor: one the client can never set up is not described as waiting"
hasnt "$DOC" "I: no .bzvol yet" "doctor: whichever the reason"
is "doctor: ordinary drives get no line about it" "$(grep -cE '\] (D|J): .*(read-only|cannot)' <<<"$DOC")" 0

# The datasets of a pool mounted read-only by a Docker that leaves them writable.
{ cat "$FX/mounts"; echo "tank/photos $FX/drive_e/photos zfs rw 0 0"; echo "tank/films $FX/drive_e/films zfs rw 0 0"; } > "$FX/old-docker"
DOC="$(cd "$FX" && as_user env BB_DRIVE_ACCESS_LIB="$LIB" BB_MOUNTS_FILE="$FX/old-docker" sh -c 'PREFIX="$1"; BZ="$2"; FIX=0; OK(){ echo "[ok] $*"; }; WARN(){ echo "[warn] $*"; }; BAD(){ echo "[FAIL] $*"; }; NOTE(){ echo "  $*"; }; . "$3"' _ "$FX/wine/" "$FX/bz" "$FX/bb-doctor-drives.sh" 2>&1)"
has "$DOC" "[warn] E: is mounted read-only, but 2 file system(s) mounted inside it can still be written to: films photos" "doctor: datasets left writable are a warning that names them"
hasnt "$DOC" "[ok] E: read-only to this container" "doctor: and the drive is not called read-only"

echo "$FAILED failures"
exit $(( FAILED > 0 ? 1 : 0 ))
