# Client-settings checks for bb-doctor, read straight from the client via bzcli.
# Sourced by bb-doctor after the drive checks.
#
# Everything above this file in bb-doctor infers the client's state from files on
# disk: registries, logs, a lock file's mtime. That is guesswork whenever the
# client disagrees, and the fault behind "No files are selected" is that
# disagreement: bzdirfilter_add can mark a drive's root entry
# "none" while the desktop client still shows it ticked, because the tick
# reflects a different setting than the one that decides whether anything is
# sent. bzcli's report command returns the answer the client gives.
#
# Only four subtrees are queried, and /backup/account is never one of them: it
# holds the account email and the login state, and nothing here needs either.
# Getting that wrong once would put a diagnostic tool in the business of leaking
# what it was built to protect.
#
# Each subtree is queried once and cached, because every call starts a Wine
# process and takes seconds. A check written naively per drive would run
# the settings query once per drive letter instead of once in total.

echo "Backblaze client settings"

_cfg_bzcli="${BBDIR}/bzcli.exe"
if [ ! -f "$_cfg_bzcli" ]; then
    if [ -f "${BBDIR}/bzserv.exe" ]; then
        NOTE "bzcli is not in this image"
    else
        NOTE "the client is not installed yet"
    fi
    echo
    return
fi

# Run bzcli against one report subtree and return its stdout. In a subshell so
# the cd cannot leak into the rest of bb-doctor, and with PATH set explicitly
# rather than trusted from the caller: bzcli.exe will not run at all unless it
# is launched from its install directory under this exact environment.
#
# Bounded, because Wine can hang on start-up and that is when the doctor is
# needed. The output goes through a file: a process a hung call leaves behind
# would hold a pipe open, and the doctor would wait on that instead. No setsid
# here, so that timeout can stop everything the call started.
_cfg_report() {
    ( cd "$BBDIR" 2>/dev/null \
      && env PATH="/opt/wine/bin:${PATH}" WINEPREFIX="$PREFIX" WINEDEBUG=-all HOME=/config \
             timeout -k 5 45 wine bzcli.exe report -v "$1" ) </dev/null >"$_cfg_tmp" 2>/dev/null
}

# Ask for one subtree and leave the answer in _cfg_out. After one call has run
# out of time the rest would too, so they are skipped.
_cfg_hung=0
_cfg_ask() {
    _cfg_out=""
    [ "$_cfg_hung" = 1 ] && return
    _cfg_report "$1"
    case $? in
        124|137) _cfg_hung=1
                 WARN "bzcli did not answer within 45 seconds, so the client's settings were not all checked" ;;
        *)       _cfg_out="$(cat "$_cfg_tmp" 2>/dev/null)" ;;
    esac
}

# No answer for $1. The time-out above has already said so once for all of them.
_cfg_unanswered() { [ "$_cfg_hung" = 1 ] || WARN "could not query bzcli for $1"; }

# A quoted string value for $2 out of the pretty-printed JSON in $1, or empty if
# the key is absent or its value is not a string.
_cfg_str() {
    printf '%s\n' "$1" | grep -o "\"$2\"[[:space:]]*:[[:space:]]*\"[^\"]*\"" | head -1 \
        | sed 's/.*"\([^"]*\)"$/\1/'
}

# A bare (unquoted) scalar value for $2, such as the true/false on has_pek.
_cfg_bool() {
    printf '%s\n' "$1" | grep -o "\"$2\"[[:space:]]*:[[:space:]]*[a-z]*" | head -1 \
        | sed 's/.*:[[:space:]]*//'
}

_cfg_tmp="$(mktemp)"
_cfg_ask /backup/license;      _cfg_license="$_cfg_out"
_cfg_ask /backup/status;       _cfg_status="$_cfg_out"
_cfg_ask /backup/installation; _cfg_install="$_cfg_out"
_cfg_ask /settings;            _cfg_settings="$_cfg_out"
rm -f "$_cfg_tmp"

# -- Sign-in ----------------------------------------------------------------------
# Before the first sign-in the client has no licence, freeze or encryption state:
# it answers {"installed": false} and null, which read as faults further down.
# The file test is install_unfinished in startapp.sh.
_cfg_signed_out=0
if [ ! -e "$BZ/bzinfo.xml" ] && [ ! -e "$BZ/bzreports/bzserv_version.txt" ]; then
    _cfg_signed_out=1
    WARN "the client is not signed in yet, so nothing is backed up"
    NOTE "sign in from the Backblaze window. If it does not ask, select Run the installer"
    NOTE "again on the Tools tab, or restart the container."
elif [ "$(_cfg_bool "$_cfg_status" installed)" = "false" ]; then
    # Signed in at some time, so a restart does not bring the installer back.
    _cfg_signed_out=1
    BAD "the client reports no backup account, although it has been signed in before"
    NOTE "open the Backblaze window and check that it still shows your account."
fi

# -- Licence --------------------------------------------------------------------
if [ "$_cfg_signed_out" = 1 ]; then
    :
elif [ -z "$_cfg_license" ]; then
    _cfg_unanswered /backup/license
else
    _cfg_lstatus="$(_cfg_str "$_cfg_license" status)"
    _cfg_lrenew="$(_cfg_str "$_cfg_license" renewal_failure)"
    # expires_<stamp> is a licence with a date on it, seen after a reinstall:
    # fine while the date is ahead, a warning inside two weeks of it.
    _cfg_lstamp="$(printf '%s' "$_cfg_lstatus" | sed -n 's/^\(trial_\)\{0,1\}expires_\([0-9]\{8\}\)[0-9]*$/\2/p')"
    if [ "$_cfg_lstatus" = "billing_active" ]; then
        OK "the licence is active"
    elif [ -n "$_cfg_lstamp" ]; then
        _cfg_ldays="$(( ( $(date -u -d "$_cfg_lstamp" +%s 2>/dev/null || echo 0) - $(date +%s) ) / 86400 ))"
        _cfg_lwhen="$(date -u -d "$_cfg_lstamp" "+%-d %B %Y" 2>/dev/null || echo "$_cfg_lstamp")"
        if [ "$_cfg_ldays" -lt 0 ]; then
            BAD "the licence expired on ${_cfg_lwhen}"
        elif [ "$_cfg_ldays" -le 14 ]; then
            WARN "the licence expires in ${_cfg_ldays} days, on ${_cfg_lwhen}"
        else
            OK "the licence is valid until ${_cfg_lwhen}"
        fi
    else
        BAD "Backblaze reports the licence as ${_cfg_lstatus:-unknown}"
        NOTE "a lapsed licence stops backups."
    fi
    if [ -n "$_cfg_lrenew" ] && [ "$_cfg_lrenew" != "none" ]; then
        BAD "the client reports a licence renewal failure: ${_cfg_lrenew}"
    fi
fi

# -- Safety freeze ----------------------------------------------------------------
if [ "$_cfg_signed_out" = 1 ]; then
    :
elif [ -z "$_cfg_status" ]; then
    _cfg_unanswered /backup/status
else
    _cfg_freeze="$(_cfg_str "$_cfg_status" safety_freeze)"
    if [ "$_cfg_freeze" = "not_frozen" ]; then
        OK "backup is not safety-frozen"
    elif [ -z "$_cfg_freeze" ]; then
        # With its service down the client answers without this value.
        WARN "the client did not say whether Backblaze has safety-frozen this backup"
    else
        BAD "Backblaze has safety-frozen this backup"
        NOTE "see https://www.backblaze.com/computer-backup/docs/resolve-a-safety-freeze"
    fi
fi

# -- Encryption ---------------------------------------------------------------------
if [ "$_cfg_signed_out" = 1 ]; then
    :
elif [ -z "$_cfg_install" ]; then
    _cfg_unanswered /backup/installation
else
    _cfg_pek="$(_cfg_bool "$_cfg_install" has_pek)"
    if [ "$_cfg_pek" = "true" ]; then
        OK "a private encryption key is set"
        NOTE "Backblaze cannot recover a forgotten private key."
    else
        NOTE "no private encryption key is set"
    fi
fi

# -- Drive selection, and the config-loop check that reuses its parse -------------
if [ -z "$_cfg_settings" ]; then
    _cfg_unanswered /settings
else
    # bzdirfilter_add is a flat array of {dir, whichfiles} objects, one entry per
    # line pair in the pretty-printed output. Paired positionally rather than by
    # locating the array's brackets: "dir" immediately followed by "whichfiles" is
    # specific to this array and does not occur elsewhere in the document.
    #
    # The JSON escapes each backslash as two characters ("d:\\" on disk means the
    # path d:\), so the doubled backslashes are collapsed after extraction, once,
    # rather than in every comparison that follows.
    _cfg_pairs="$(printf '%s\n' "$_cfg_settings" | awk '
        /"dir"[[:space:]]*:/ {
            d = $0
            sub(/.*"dir"[[:space:]]*:[[:space:]]*"/, "", d)
            sub(/",?[[:space:]]*$/, "", d)
            dir = d
            next
        }
        /"whichfiles"[[:space:]]*:/ {
            w = $0
            sub(/.*"whichfiles"[[:space:]]*:[[:space:]]*"/, "", w)
            sub(/",?[[:space:]]*$/, "", w)
            print dir "\t" w
            next
        }
    ' | sed 's/\\\\/\\/g')"

    # Where /config resolves to, so the loop check below can ask whether a mapped
    # drive covers it. Resolved once: readlink -f is not free and every drive in
    # the loop is compared against the same target.
    # The directory under a drive root that is the config directory itself,
    # by device and inode, a few levels down at most. Empty when none.
    _cfg_find_config_in() {
        for _cfg_c in $(find "$1" -maxdepth 4 -xdev -type d -inum "${2#*:}" 2>/dev/null | tr ' ' '\001'); do
            _cfg_c="$(printf '%s' "$_cfg_c" | tr '\001' ' ')"
            [ "$(stat -c %d:%i "$_cfg_c" 2>/dev/null)" = "$2" ] && { printf '%s' "$_cfg_c"; return 0; }
        done
        return 0
    }
    _cfg_config_dir="${CONFIG_DIR:-/config}"
    _cfg_config_real="$(readlink -f "$_cfg_config_dir" 2>/dev/null)"
    # Device and inode as well: a pool mapped as a drive and the config
    # directory bound from a path inside that pool are the same directory
    # through two mounts, and path resolution cannot show it. On the
    # test host the cache pool became Y: with /config at Y:\appdata\Backblaze64
    # and the path comparison read "not inside any mapped drive".
    _cfg_config_id="$(stat -c %d:%i "$_cfg_config_dir" 2>/dev/null)"
    _cfg_config_winpath=""

    _cfg_drives=0
    for _cfg_link in "${PREFIX}dosdevices"/[d-z]:; do
        [ -L "$_cfg_link" ] || continue
        _cfg_root="$(readlink -f "$_cfg_link" 2>/dev/null)"
        # Wine maps z: to / by default. That is the container, not a source
        # drive, and the client having no entry for it is the right state, so
        # warning about it would send someone to add a selection that must not
        # exist.
        [ "$_cfg_root" = "/" ] && continue
        _cfg_drives=$((_cfg_drives+1))
        _cfg_letter="$(basename "$_cfg_link" | cut -c1)"
        _cfg_disp="$(printf '%s' "$_cfg_letter" | tr 'a-z' 'A-Z')"

        # tolower() on both sides: bzcli's JSON is not guaranteed to give the
        # drive letter back in the same case the dosdevices symlink uses (the
        # config-exclusion check below already treats the JSON side this way).
        _cfg_which="$(printf '%s\n' "$_cfg_pairs" \
            | awk -F'\t' -v want="${_cfg_letter}:\\" 'tolower($1)==tolower(want){print $2; exit}')"
        # A drive with no filter entry is backed up when it is in the client's
        # volume list, the <bzvolume mountPointPath="X:\"> records in
        # bzinfo.xml: the client writes a per-drive filter only to override the
        # default, so D: carries one from its first setup and a disk added
        # later does not. On 2026-10-07 five newly mapped disks were in that
        # list and being scanned while this check still said "no selection
        # entry" for each. Absence from the list means the window's tick was
        # never saved.
        _cfg_listed=0
        grep -qi "<bzvolume [^>]*mountPointPath=\"${_cfg_letter}:\\\\\"" "$BZ/bzinfo.xml" 2>/dev/null && _cfg_listed=1
        case "$_cfg_which" in
            all)  OK "${_cfg_disp}: the client is set to back this drive up" ;;
            none) BAD "${_cfg_disp}: the client is set NOT to back this drive up"
                  NOTE "this is what produces \"No files are selected\". Check the drive in the"
                  NOTE "client's Settings window." ;;
            *)    if [ "$_cfg_listed" = 1 ]; then
                      OK "${_cfg_disp}: in the client's volume list, backed up by default"
                  else
                      WARN "${_cfg_disp}: not in the client's volume list, so it is not scanned"
                      NOTE "tick it in the client's Settings window and press OK while the backup is paused."
                      NOTE "A save made while a pass is transmitting is abandoned."
                  fi ;;
        esac

        # Does this drive's mount hold /config? Found by comparing resolved real
        # paths rather than the container mount points, since a symlinked /config
        # would otherwise read as living nowhere.
        if [ -z "$_cfg_config_winpath" ] && [ -n "$_cfg_config_real" ] && [ -n "$_cfg_root" ]; then
            case "$_cfg_config_real" in
                "$_cfg_root")
                    _cfg_config_winpath="${_cfg_letter}:\\"
                    ;;
                "$_cfg_root"/*)
                    _cfg_rel="${_cfg_config_real#"$_cfg_root"/}"
                    _cfg_config_winpath="${_cfg_letter}:\\$(printf '%s' "$_cfg_rel" | tr '/' '\\')\\"
                    ;;
            esac
        fi
        if [ -z "$_cfg_config_winpath" ] && [ -n "$_cfg_config_id" ] && [ -n "$_cfg_root" ]; then
            _cfg_hit="$(_cfg_find_config_in "$_cfg_root" "$_cfg_config_id")"
            if [ -n "$_cfg_hit" ]; then
                _cfg_rel="${_cfg_hit#"$_cfg_root"/}"
                _cfg_config_winpath="${_cfg_letter}:\\$(printf '%s' "$_cfg_rel" | tr '/' '\\')\\"
            fi
        fi
    done
    [ "$_cfg_drives" = 0 ] && WARN "no drives mapped: the drive selection check has nothing to look at"

    # -- The container's own config directory must not be a backup target ---------
    # The client's XML rules exclude too: a rule whose folder prefix covers the
    # directory and that sets no other criterion excludes it on every drive.
    # The Settings tab's Exclusions panel makes that rule for it.
    _cfg_xml_excluded=0
    if [ -n "$_cfg_config_winpath" ] && [ -r "$BZ/bzexcluderules_editable.xml" ]; then
        _cfg_noletter="$(printf '%s' "$_cfg_config_winpath" | cut -c2- | tr 'A-Z' 'a-z')"
        for _cfg_pfx in $(grep -o '<excludefname_rule[^>]*/>' "$BZ/bzexcluderules_editable.xml" 2>/dev/null \
                | grep 'contains_1="\*"' | grep 'contains_2="\*"' | grep 'doesNotContain="\*"' \
                | grep 'endsWith="\*"' | grep 'hasFileExtension="\*"' \
                | sed -n 's/.*skipFirstCharThenStartsWith="\([^"]*\)".*/\1/p' | tr 'A-Z' 'a-z' | tr ' ' '\001'); do
            _cfg_pfx="$(printf '%s' "$_cfg_pfx" | tr '\001' ' ')"
            [ "$_cfg_pfx" = "*" ] && continue
            case "$_cfg_noletter" in "$_cfg_pfx"*) _cfg_xml_excluded=1 ;; esac
        done
    fi
    if [ -z "$_cfg_config_winpath" ]; then
        OK "the container's own config directory is not inside any mapped drive"
    else
        _cfg_config_lc="$(printf '%s' "$_cfg_config_winpath" | tr 'A-Z' 'a-z')"
        _cfg_excluded=0
        while IFS="$(printf '\t')" read -r _cfg_d _cfg_w; do
            [ -n "$_cfg_d" ] || continue
            [ "$_cfg_w" = "none" ] || continue
            _cfg_d_lc="$(printf '%s' "$_cfg_d" | tr 'A-Z' 'a-z')"
            case "$_cfg_config_lc" in
                "$_cfg_d_lc"*) _cfg_excluded=1 ;;
            esac
        done <<CFGEOF
$_cfg_pairs
CFGEOF
        if [ "$_cfg_excluded" = 1 ]; then
            OK "the container's own config directory is excluded from backup"
        elif [ "$_cfg_xml_excluded" = 1 ]; then
            OK "the container's own config directory is excluded from backup by an XML rule"
        else
            BAD "the container's own config directory is inside a backed-up drive and is not excluded"
            # bb-doctor's OK/BAD/WARN/NOTE all print via echo, and dash's echo treats a
            # bare backslash as the start of an escape (a stray "\c" here would
            # swallow the rest of the line). Doubled, each pair round-trips back to the
            # single backslash the Windows path needs.
            _cfg_winpath_disp="$(printf '%s' "$_cfg_config_winpath" | sed 's/\\/\\\\/g')"
            NOTE "exclude ${_cfg_winpath_disp} in the client's Settings > Exclusions."
            NOTE "left as it is, the client backs up its own bookkeeping, which changes what it just"
            NOTE "backed up, which the next pass then backs up again: an endless loop."
        fi
    fi
fi

echo
