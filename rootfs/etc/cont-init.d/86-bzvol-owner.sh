#!/bin/sh
# Give a new .bzvol folder to the user the client runs as.
#
# A drive can be mounted read-only with its .bzvol folder mounted again on top,
# as /usr/local/lib/bb-drive-access.sh explains. A drive that has never been
# backed up has no such folder, so Docker creates it on the host, owned by root.
# The client does not run as root. It could not write there and would refuse the
# drive.
#
# Only an empty folder that belongs to root is changed. One with something in it
# is a drive's identity and stays as it is.
#
# The base image stops the container when a start-up script fails, so whatever
# happens here is logged and the script ends with success.

uid="${USER_ID:-}"
gid="${GROUP_ID:-}"
case "$uid" in ''|*[!0-9]*|0) exit 0 ;; esac
case "$gid" in ''|*[!0-9]*) gid="$uid" ;; esac
[ -r /usr/local/lib/bb-drive-access.sh ] || exit 0
. /usr/local/lib/bb-drive-access.sh

for vol in /drive_[d-z]/.bzvol; do
    [ -d "$vol" ] && [ ! -L "$vol" ] || continue
    [ "$(stat -c %u "$vol" 2>/dev/null)" = 0 ] || continue
    entries="$(ls -A "$vol" 2>/dev/null)" || continue
    [ -z "$entries" ] || continue
    # The drive's own copy of the folder, with nothing mounted on it. startapp.sh
    # and bb-doctor say what is missing.
    [ "$(bb_drive_mount_mode "$vol")" = rw ] || continue
    if chown "$uid:$gid" "$vol" 2>/dev/null; then
        echo "$vol is new and empty: given to user $uid, which Backblaze runs as."
    else
        echo "WARNING: $vol belongs to root and could not be given to user $uid, so Backblaze cannot write to it."
    fi
done
exit 0
