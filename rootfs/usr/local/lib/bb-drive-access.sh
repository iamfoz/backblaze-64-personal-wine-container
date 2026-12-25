# Whether the client can write where it has to on a mapped drive. Sourced by
# startapp.sh, by bb-doctor and by /etc/cont-init.d/86-bzvol-owner.sh.
#
# The client writes to one folder on a drive, .bzvol at its top, which holds the
# drive's identity and the parts of a large file while it uploads. Everything
# else is only read, so a drive can be mounted read-only with that one folder
# mounted again on top of it:
#
#   -v /mnt/user/photos:/drive_d:ro
#   -v /mnt/user/photos/.bzvol:/drive_d/.bzvol
#
# Tested with the scanner of client 10.x on 2026-12-24: it stamps such a drive
# and lists every file on it. A drive with nowhere to write it refuses.

# "ro" or "rw": how the file system that holds this path is mounted. Read from
# the mount table, because [ -w ] is false for the wrong owner as well, and the
# two need different repairs. The table writes a space, tab, newline or backslash
# in a path as an octal escape. The path is passed in the environment, because
# awk -v would interpret a backslash in it.
bb_drive_mount_mode() {
    _BB_P="$1" awk '
        BEGIN { p = ENVIRON["_BB_P"] }
        { gsub(/\\040/, " ", $2); gsub(/\\011/, "\t", $2); gsub(/\\012/, "\n", $2); gsub(/\\134/, "\\", $2) }
        $2 == p || $2 == "/" || index(p, $2 "/") == 1 {
            if (length($2) >= n) { n = length($2); o = "," $4 "," }
        }
        END { m = "rw"; if (o ~ /,ro,/) m = "ro"; print m }
    ' "${BB_MOUNTS_FILE:-/proc/mounts}" 2>/dev/null
}

# Folders on the drive whose root is $1 that are mounts of their own, read-write,
# one to a line. A read-only drive does not protect these. Before Docker 25, or
# on a kernel before 5.12, a read-only mount leaves the file systems mounted
# inside it writable, so a ZFS pool's datasets would be. .bzvol is meant to be.
bb_drive_writable_inside() {
    _BB_P="$1/" awk '
        BEGIN { p = ENVIRON["_BB_P"] }
        { gsub(/\\040/, " ", $2); gsub(/\\011/, "\t", $2); gsub(/\\012/, "\n", $2); gsub(/\\134/, "\\", $2) }
        index($2, p) == 1 {
            name = substr($2, length(p) + 1)
            if (name == ".bzvol" || index(name, ".bzvol/") == 1) next
            if (("," $4 ",") ~ /,ro,/) delete w[name]; else w[name] = 1
        }
        END { for (name in w) print name }
    ' "${BB_MOUNTS_FILE:-/proc/mounts}" 2>/dev/null | sort
}

# What the user running this can do on the drive whose root is $1:
#   open       write to .bzvol, or create it. The drive is mounted read-write
#   protected  write to .bzvol and nowhere else: the drive is mounted read-only
#   read-only  nothing: the drive is mounted read-only and so is any .bzvol
#   denied     nothing: the owner or mode of .bzvol, or of the root, forbids it
bb_drive_access() {
    _bb_da_vol="$1/.bzvol"
    _bb_da_state=open
    if [ "$(bb_drive_mount_mode "$1")" = ro ]; then
        _bb_da_state=protected
        if [ ! -d "$_bb_da_vol" ] || [ "$(bb_drive_mount_mode "$_bb_da_vol")" = ro ]; then
            echo read-only
            return
        fi
    fi
    [ -d "$_bb_da_vol" ] || _bb_da_vol="$1"
    if [ -w "$_bb_da_vol" ] && [ -x "$_bb_da_vol" ]; then
        echo "$_bb_da_state"
    else
        echo denied
    fi
}
