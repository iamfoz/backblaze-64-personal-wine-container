# Key store for the /api/v1 surface, shared by bb-monitor-web and bb-apikey.
#
# A consumer outside the browser cannot reach the monitor's data any other way:
# it runs on the host or elsewhere on the network, the data is inside the
# container, and /monitor/ sits behind nginx's auth_request, which expects a
# browser session. So /api/v1 is exempted from that and defends itself with a key.
#
# The surface is live when an unrevoked key exists AND the switch is on. The
# switch exists so a key can be kept, wired into a dashboard, while the API is
# turned off for a while. Without it the only way off was to revoke and the only
# way back was a new key in every consumer. With no key there is nothing to
# switch, and a fresh container answers 404 rather than 403 on every /api/v1
# path, because a 403 would confirm the endpoint is there.

import base64, contextlib, fcntl, hashlib, hmac, json, os, re, tempfile, threading, time

DIR = "/config/bb-api"
KEYS = DIR + "/keys.json"
LOCK = DIR + "/.lock"
SETTINGS = DIR + "/settings.json"      # {"enabled": bool}, absent means on

# Every change to the store is read-modify-write, and there are two writers: this
# service, threaded, and bb-apikey in a separate process. Without a lock, recording
# a key's last use writes back a list read before a key was created, and the new
# key is gone. Measured before this existed: 40 of 41 keys created during a poll
# were lost. The threading lock covers this process, the file lock covers the
# other one.
_tlock = threading.RLock()


class StoreError(OSError):
    """The store cannot be opened for writing. The text is a whole sentence for
    the page or the terminal, with the command that puts it right."""


@contextlib.contextmanager
def _mutate():
    os.makedirs(DIR, exist_ok=True)
    # Here rather than in _write, because quiet hours and the notification
    # endpoints write through this lock too and can create the directory before
    # a key is ever minted. Left to _write it stayed at the umask's 0755, on a
    # directory that is on the user's share.
    try:
        os.chmod(DIR, 0o700)
    except OSError:
        pass        # not ours to tighten, which _own_like_config reports on
    _own_like_config(DIR)
    with _tlock:
        try:
            fd = os.open(LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        except OSError as exc:
            raise StoreError("Cannot save: %s could not be opened (%s). If it belongs to another "
                             "user, run: docker exec Backblaze64 chown -R --reference=%s %s"
                             % (LOCK, exc.strerror, os.path.dirname(DIR), DIR)) from exc
        try:
            # A lock first made by root would shut the service out of every
            # later write. Root puts an existing one right here too.
            _own_like_config(LOCK)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

SCHEMA = 1                      # payload contract version, sent on every response

# Permissions are per operation, not per group. A key issued so that something can
# kick off a backup has no business also being able to pause one, and the two are
# not a ladder: neither implies the other. Groups exist only so a person can say
# "all of control" without ticking every box, and are expanded on the way in, so
# what gets stored is always the explicit list.
PERMISSIONS = {
    "read":               "Read status: rates, progress, memory, latency, health.",
    "read:files":         "Also see the names of files being backed up.",
    "control:backup-now": "Start a backup if one is not already running.",
    "control:pause":      "Pause a running backup.",
    "report":             "Generate and download a diagnostic bundle.",
    "diagnose":           "Run bb-doctor, bb-health and bb-version and read their output.",
    "diagnose:repair":    "Also run bb-doctor --fix, which changes files in the prefix.",
    # Reading what the client is set to needs only "read". This is for changing
    # it. The set of settings a key can reach is fixed in bbconfig.WRITABLE, and
    # excludes anything that decides what is backed up: the file
    # selection, the exclusions and the schedule are not reachable over HTTP at
    # all, because a wrong edit there stops a backup rather than slowing one.
    "configure":          "Change the backup client's settings: threads, throttle, and the like.",
}

# Ordered for display, and it is the order the settings tab renders in.
ORDER = ("read", "read:files", "control:backup-now", "control:pause", "report",
         "diagnose", "diagnose:repair", "configure")

# "read" is a permission, so it is not also a group name. A key
# that should see file names is granted read:files alongside it. "diagnose" is
# the same shape: a permission, with diagnose:repair granted alongside it. It is
# not a group as well, because expand() would then turn a request
# for the check-only permission into both.
GROUPS = {"control": ("control:backup-now", "control:pause")}
DIAGNOSE = ("diagnose", "diagnose:repair")     # either admits a key to the tools

# Nothing is held back at present. An entry here is refused at creation as well as
# being greyed in the settings tab, so a permission cannot be granted before the
# thing it governs exists.
RESERVED = ()


def expand(names):
    """Group names to their members, everything else through unchanged."""
    out = []
    for n in names:
        out.extend(GROUPS.get(n, (n,)))
    return sorted(set(out))

# bb64_<id>_<secret>: the id is public so a key can be named, listed and revoked
# without the secret ever being recoverable or shown twice.
_KEY_RE = re.compile(r"^bb64_([0-9a-f]{8})_([A-Za-z0-9_-]{43})$")


def _now():
    return int(time.time())


def _read():
    try:
        with open(KEYS, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _own_like_config(path):
    """Give `path` the ownership /config already has.

    bb-apikey is normally run through `docker exec`, which is root, while the
    service runs as the container's own user. Left alone, root creates the store
    0700 root-owned and the service cannot open it. Keys created on the command
    line never appear, and the API answers 404 as though none existed.
    /config is already owned correctly, so its ownership is the answer, and this
    repairs a store created before the fix the next time a key is written.
    """
    try:
        st = os.stat(os.path.dirname(DIR) or "/config")
        # Never through a link: root runs this in a folder another user can write to.
        now = os.lstat(path)
        if (now.st_uid, now.st_gid) != (st.st_uid, st.st_gid):
            os.lchown(path, st.st_uid, st.st_gid)
    except OSError:
        pass    # not privileged enough to change it, so it is already ours


def _write(records):
    os.makedirs(DIR, exist_ok=True)
    _own_like_config(DIR)
    # Written through a temporary file in the same directory so a crash mid-write
    # cannot leave a truncated key store, which would lock the owner out.
    fd, tmp = tempfile.mkstemp(dir=DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(records, fh, indent=2, sort_keys=True)
        os.chmod(tmp, 0o600)
        _own_like_config(tmp)
        os.replace(tmp, KEYS)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _hash(secret):
    return hashlib.sha256(secret.encode("ascii")).hexdigest()


def create(label, scopes, expires_in_days=None):
    """Mint a key. Returns (record, secret_once). The secret is never stored.

    `expires_in_days` of None means it never expires, which is the right answer
    for something wired into a dashboard that should keep working. A key handed
    to someone for a support thread is the case that wants a date on it.
    """
    # One bounded line. The store is read back on every API request, so a
    # multi-megabyte label would be re-parsed on every poll, and the label is
    # written to the container log, where a newline could forge a line.
    label = (label or "").replace("\r", " ").replace("\n", " ").strip()[:60]
    scopes = expand(scopes)
    bad = [s for s in scopes if s not in PERMISSIONS]
    if bad:
        raise ValueError("unknown permission: %s" % ", ".join(bad))
    held = [s for s in scopes if s in RESERVED]
    if held:
        raise ValueError("not available yet: %s" % ", ".join(held))
    if not scopes:
        raise ValueError("a key needs at least one permission")
    with _mutate():
        return _create_locked(label, scopes, expires_in_days)


def _create_locked(label, scopes, expires_in_days):
    records = _read()
    while True:
        kid = os.urandom(4).hex()
        if not any(r["id"] == kid for r in records):
            break
    secret = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii").rstrip("=")
    if expires_in_days is not None:
        try:
            days = float(expires_in_days)
        except (TypeError, ValueError):
            raise ValueError("expiry must be a number of days, or none")
        if days <= 0:
            raise ValueError("expiry must be more than zero days")
        expires = _now() + int(days * 86400)
    else:
        expires = None
    rec = {"id": kid, "label": label, "scopes": sorted(scopes),
           "hash": _hash(secret), "created": _now(),
           "last_used": None, "revoked": None, "expires": expires}
    records.append(rec)
    _write(records)
    return rec, "bb64_%s_%s" % (kid, secret)


def revoke(kid):
    with _mutate():
        records = _read()
        for r in records:
            if r["id"] == kid and not r["revoked"]:
                r["revoked"] = _now()
                _write(records)
                return True
    return False


def listing():
    """Records without the hash, for display. `state` saves every caller from
    working out the same three-way answer."""
    now = _now()
    out = []
    for r in _read():
        row = {k: v for k, v in r.items() if k != "hash"}
        row.setdefault("expires", None)      # keys minted before expiry existed
        row["state"] = ("revoked" if r["revoked"]
                        else "expired" if expired(r, now) else "active")
        out.append(row)
    return out


def expired(rec, now=None):
    exp = rec.get("expires")
    return bool(exp) and (now or _now()) >= exp


def active():
    """Keys that would authenticate right now. Expired and revoked keys do not
    keep the surface alive."""
    now = _now()
    return [r for r in _read() if not r["revoked"] and not expired(r, now)]


def enabled():
    """The switch. Absent settings mean on, so a store made before the switch
    existed behaves as it always did."""
    try:
        with open(SETTINGS, encoding="utf-8") as fh:
            return bool(json.load(fh).get("enabled", True))
    except (OSError, ValueError, AttributeError):
        return True


def set_enabled(on):
    with _mutate():
        fd, tmp = tempfile.mkstemp(dir=DIR)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"enabled": bool(on)}, fh)
            os.chmod(tmp, 0o600)
            _own_like_config(tmp)
            os.replace(tmp, SETTINGS)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    return bool(on)


def live():
    """Whether /api/v1 answers at all: a key that could authenticate, and the
    switch on. Everything that gated on active() for liveness gates on this."""
    return enabled() and bool(active())


def delete(kid):
    """Remove a revoked or expired key's record for good. An active key cannot
    be deleted, only revoked, so the table never loses a key that something
    might still be using without a revocation on record first."""
    with _mutate():
        records = _read()
        for i, r in enumerate(records):
            if r["id"] == kid:
                if not r["revoked"] and not expired(r):
                    return False
                del records[i]
                _write(records)
                return True
    return False


def verify(presented, scope):
    """(ok, key_id_or_None). key_id is returned on a parseable id even when the
    secret is wrong, so a failure can be logged without ever touching the secret.

    `scope` is one permission, a tuple meaning any one of them, or None meaning
    any valid key.
    """
    if not presented:
        return False, None
    m = _KEY_RE.match(presented.strip())
    if not m:
        return False, None
    kid, secret = m.group(1), m.group(2)
    want = _hash(secret)
    for r in _read():
        if r["id"] != kid:
            continue
        # compare_digest even though both sides are hex of a 256-bit random value:
        # the cost is nothing and it keeps the comparison free of timing shape.
        if not hmac.compare_digest(r["hash"], want):
            return False, kid
        if r["revoked"] or expired(r) or not enabled():
            return False, kid
        if scope is not None:
            want = scope if isinstance(scope, (tuple, list)) else (scope,)
            if not any(w in r["scopes"] for w in want):
                return False, kid
        return True, kid
    return False, kid


def perms(kid):
    """What a key holds, so a caller can be told what it may do without
    having to probe each endpoint and collect 401s."""
    for r in _read():
        if r["id"] == kid and not r["revoked"] and not expired(r):
            return list(r["scopes"])
    return []


TOUCH_RESOLUTION = 60     # seconds, see touch()


def touch(kid):
    """Record use. Best effort: a read must not fail because this could not write.

    Rewriting the key store on every request would mean a full read and an atomic
    replace per poll, which for a consumer polling every couple of seconds is a
    steady stream of writes to /config for a timestamp nobody reads at that
    resolution. Coarse to the minute instead.
    """
    try:
        # Unlocked check first: at a poll every couple of seconds this
        # returns almost every time, so the lock is barely contended.
        for r in _read():
            if r["id"] == kid and r["last_used"] \
                    and _now() - r["last_used"] < TOUCH_RESOLUTION:
                return
        with _mutate():
            records = _read()
            for r in records:
                if r["id"] == kid:
                    now = _now()
                    if r["last_used"] and now - r["last_used"] < TOUCH_RESOLUTION:
                        return
                    r["last_used"] = now
                    _write(records)
                    return
    except OSError:
        pass
