# Settings export and import: one JSON file holding everything this container
# keeps for itself, so a rebuild or a move to another host is a file rather
# than a copy of the whole appdata directory.
#
# What goes in, by section:
#   api_keys        the key records (hashes, labels, scopes, expiry) and the
#                   API switch. A restored hash is the same key, so a client
#                   that held bb64_... before keeps working.
#   notifications   endpoints, events, the skipped-files threshold
#   quiet_hours     the windows and the switch
#   warnings        dismissed warnings and hidden kinds
#   recovery        the automatic-recovery switch, when set on the page
#   doctor          bb-doctor's read-speed search depth
#   mountpoints     the drives whose datasets show as folders, when set on the page
#   wine            the Wine patch switches, when set on the page. A switch the
#                   destination's Wine does not carry is skipped with a note
#   client          the Backblaze client's writable settings, as values.
#                   Import writes back through bzcli the ones that differ
#
# Never in the file: the computer identity (hguid), the drive stamps under
# .bzvol, the volume list, the drive selections and exclusions, or any backup
# state. A file that could stamp a second container with the same identity
# would set two machines on one backup, and Backblaze removes files when the
# stamps stop agreeing. Moving a backup is a copy of appdata or an inherit.
#
# Secrets. The key hashes, and the notification endpoints whole (a webhook
# URL is itself a secret), are the sensitive part. With a passphrase they go
# into the file encrypted. Without one they are left out and the file records
# which sections are missing, so a file made without a passphrase is safe to
# keep anywhere and still restores everything else.
#
# The encryption uses nothing outside the standard library, which is all the
# image has: scrypt for the key, then HMAC-SHA256 as a keystream in counter
# mode and HMAC-SHA256 over nonce and ciphertext as the tag. The tag is checked
# before anything is decrypted, so a wrong passphrase and a damaged file are
# the same refusal. Every parameter is written into the file, so a later
# version can read an older file without guessing.
#
# Versioning. `version` is the file format. An import migrates an older file
# forward through MIGRATIONS before reading it, and refuses a newer one
# rather than guessing at fields it does not know.

import base64, hashlib, hmac, json, os, time

import bbapi, bbconfig, bbdismiss, bbdoctor, bbexclude, bbmounts, bbnotify, bbquiet, bbrecover, bbwine

FORMAT = "bb64-settings"
VERSION = 1
SECTIONS = ("api_keys", "notifications", "quiet_hours", "warnings", "recovery", "doctor", "mountpoints",
            "wine", "exclusions", "client")
SECRET_SECTIONS = ("api_keys", "notifications")

KDF = {"name": "scrypt", "n": 1 << 15, "r": 8, "p": 1}
CIPHER = "hmac-sha256-ctr"
MAX_FILE = 1 << 20          # a settings file is kilobytes, so anything near this is not one

# Older formats are brought up to date one step at a time. None yet: the
# table is here so the first change to the format has a place to go and a
# test to prove it lands.
MIGRATIONS = {}


# ---- encryption --------------------------------------------------------------

def _b64(b):
    return base64.b64encode(b).decode("ascii")


def _unb64(s):
    try:
        return base64.b64decode(s, validate=True)
    except (ValueError, TypeError):
        raise ValueError("the encrypted part of the file is not intact")


def _keys(passphrase, salt, n, r, p):
    if not isinstance(passphrase, str) or not passphrase:
        raise ValueError("a passphrase is needed")
    dk = hashlib.scrypt(passphrase.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=64,
                        maxmem=256 * 1024 * 1024)
    return dk[:32], dk[32:]


def _stream(key, nonce, length):
    out, counter = bytearray(), 0
    while len(out) < length:
        out += hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        counter += 1
    return bytes(out[:length])


def seal(passphrase, obj):
    """Encrypt a JSON-able object under a passphrase. Returns the box that
    goes into the file, with every parameter needed to open it."""
    salt, nonce = os.urandom(16), os.urandom(16)
    enc_key, mac_key = _keys(passphrase, salt, KDF["n"], KDF["r"], KDF["p"])
    plain = json.dumps(obj, sort_keys=True).encode("utf-8")
    cipher = bytes(a ^ b for a, b in zip(plain, _stream(enc_key, nonce, len(plain))))
    tag = hmac.new(mac_key, nonce + cipher, hashlib.sha256).hexdigest()
    return {"kdf": KDF["name"], "salt": _b64(salt), "n": KDF["n"], "r": KDF["r"], "p": KDF["p"],
            "cipher": CIPHER, "nonce": _b64(nonce), "data": _b64(cipher), "tag": tag}


def open_(passphrase, box):
    """The object seal() put in the box, or ValueError when the passphrase is
    wrong or the box has been altered. The two are not told apart."""
    if not isinstance(box, dict):
        raise ValueError("the encrypted part of the file is not intact")
    if box.get("kdf") != KDF["name"] or box.get("cipher") != CIPHER:
        raise ValueError("the file's encryption (%s, %s) is not one this build can open"
                         % (box.get("kdf"), box.get("cipher")))
    try:
        n, r, p = int(box["n"]), int(box["r"]), int(box["p"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("the encrypted part of the file is not intact")
    if not (1024 <= n <= 1 << 20 and 1 <= r <= 32 and 1 <= p <= 16):
        raise ValueError("the file's key derivation parameters are out of range")
    salt, nonce, cipher = _unb64(box.get("salt", "")), _unb64(box.get("nonce", "")), _unb64(box.get("data", ""))
    if len(salt) < 8 or len(nonce) < 8:
        raise ValueError("the encrypted part of the file is not intact")
    enc_key, mac_key = _keys(passphrase, salt, n, r, p)
    tag = hmac.new(mac_key, nonce + cipher, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(tag, str(box.get("tag", ""))):
        raise ValueError("wrong passphrase, or the file has been altered")
    plain = bytes(a ^ b for a, b in zip(cipher, _stream(enc_key, nonce, len(cipher))))
    try:
        return json.loads(plain.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ValueError("wrong passphrase, or the file has been altered")


# ---- export ------------------------------------------------------------------

def _client_settings():
    d = bbconfig.cached() if bbconfig.available() else None
    if not d:
        return None
    cur = d.get("settings") or {}
    return {k: cur.get(k) for k in bbconfig.WRITABLE if cur.get(k) is not None}


def export(passphrase=None, build=None):
    """The settings file as a dict. With a passphrase the secrets are in it,
    encrypted. Without one they are left out and `omitted` names them."""
    notify = bbnotify.load()
    doc = {
        "format": FORMAT, "version": VERSION,
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "build": build or "",
        "sections": {
            "notifications": {"endpoints": [], "events": notify["events"],
                              "skipped_threshold": notify["skipped_threshold"]},
            "quiet_hours": bbquiet.load(),
            # Not a wait for an upload: it is over by then, and a version from
            # before that warning would refuse the whole file for its key.
            "warnings": {"dismissed": {k: v for k, v in bbdismiss.load()["keys"].items()
                                       if not k.startswith(WAITS)},
                         "hidden": sorted(bbdismiss.hidden())},
        },
    }
    stored = bbrecover.load()
    if stored:
        doc["sections"]["recovery"] = {"watchdog": stored["enabled"]}
    doc["sections"]["doctor"] = bbdoctor.load()
    mounts = bbmounts.load()
    if mounts is not None:
        doc["sections"]["mountpoints"] = mounts
    switches = bbwine.load()
    if switches:
        doc["sections"]["wine"] = {"switches": {k: v == "1" for k, v in switches.items()}}
    # The managed rules only, as the page holds them: the rules the client
    # wrote are regenerated by the client and belong to the install, not the settings.
    doc["sections"]["exclusions"] = {"rules": [{f: r[f] for f in bbexclude.FIELDS}
                                               for r in bbexclude.load()["rules"]]}
    client = _client_settings()
    if client:
        doc["sections"]["client"] = {"settings": client}
    else:
        doc.setdefault("notes", []).append("client settings not included: no reading was in hand")
    secrets = {"api_keys": {"records": bbapi._read(), "enabled": bbapi.enabled()},
               "endpoints": notify["endpoints"]}
    if passphrase:
        doc["secrets"] = seal(passphrase, secrets)
        doc["secret_sections"] = list(SECRET_SECTIONS)
    else:
        # The endpoints minus everything that identifies or authenticates: a
        # reminder of what was set up, not enough to send to it. The body template
        # is left out as well: some services take their key in the body.
        doc["sections"]["notifications"]["endpoints"] = [
            {"id": e.get("id"), "label": e.get("label"), "kind": e.get("kind"),
             "url": "", "auth": e.get("auth", "none"), "user": "", "token": "",
             "template": ""}
            for e in notify["endpoints"]]
        doc["omitted"] = list(SECRET_SECTIONS)
    return doc


# ---- import ------------------------------------------------------------------

def _check_doc(doc):
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise ValueError("not a Backblaze 64 settings file")
    try:
        ver = int(doc.get("version"))
    except (TypeError, ValueError):
        raise ValueError("the file has no version")
    if ver > VERSION:
        raise ValueError("the file is version %d and this build reads up to %d, so update the container first"
                         % (ver, VERSION))
    while ver < VERSION:
        if ver not in MIGRATIONS:
            raise ValueError("the file is version %d, which this build cannot read" % ver)
        doc = MIGRATIONS[ver](doc)
        ver += 1
        doc["version"] = ver
    if not isinstance(doc.get("sections"), dict):
        raise ValueError("the file has no sections")
    return doc


def _check_key_records(records):
    if not isinstance(records, list):
        raise ValueError("api_keys must be a list of key records")
    out = []
    for r in records:
        if not isinstance(r, dict):
            raise ValueError("each key record must be an object")
        kid, h = str(r.get("id") or ""), str(r.get("hash") or "")
        if len(kid) != 8 or any(c not in "0123456789abcdef" for c in kid):
            raise ValueError("a key record has a malformed id")
        if len(h) != 64 or any(c not in "0123456789abcdef" for c in h):
            raise ValueError("a key record has a malformed hash")
        scopes = r.get("scopes")
        if not isinstance(scopes, list) or not all(isinstance(s, str) and s for s in scopes):
            raise ValueError("a key record has malformed scopes")
        rec = {"id": kid, "label": bbnotify.clean_label(r.get("label")) or kid,
               "scopes": sorted(set(scopes))[:32], "hash": h,
               "created": int(r.get("created") or 0),
               "last_used": r.get("last_used") if isinstance(r.get("last_used"), int) else None,
               "revoked": r.get("revoked") if isinstance(r.get("revoked"), int) else None,
               "expires": r.get("expires") if isinstance(r.get("expires"), int) else None}
        out.append(rec)
    if len({r["id"] for r in out}) != len(out):
        raise ValueError("two key records share an id")
    return out


# A dismissed wait for an upload belongs to this container, so a settings file
# neither carries one nor takes one away.
WAITS = "noupload:"


def _check_warnings(sec):
    if not isinstance(sec, dict):
        raise ValueError("warnings must be an object")
    keys = {}
    for key, rec in (sec.get("dismissed") or {}).items():
        if not bbdismiss.KEY.match(str(key)) or not isinstance(rec, dict):
            raise ValueError("a dismissed warning has a malformed key")
        if str(key).startswith(WAITS):
            continue
        keys[str(key)] = {"at": int(rec.get("at") or 0),
                          "text": str(rec.get("text") or "")[:200]}
    hidden = sec.get("hidden") or []
    if not isinstance(hidden, list) or not all(bbdismiss.KIND.match(str(k)) for k in hidden):
        raise ValueError("hidden warning kinds are malformed")
    return {"keys": keys, "hidden": sorted({str(k) for k in hidden})}


class Stopped(ValueError):
    """An import that failed while writing. `applied` names the sections that
    were already in place by then."""

    def __init__(self, message, applied):
        super().__init__(message)
        self.applied = applied


def import_(doc, passphrase=None, sections=None, write_client=None):
    """Apply a settings file. Returns a report {applied, skipped, notes}, or
    raises ValueError with a message for the page before anything is written:
    every section is checked first, so a bad file changes nothing. What can
    still go wrong after that is a write, such as a full disk, and that raises
    Stopped, which carries what was applied before it.

    `sections` limits what is applied. None means everything in the file.
    `write_client` is the function that writes one client setting, for tests.
    It defaults to bbconfig.write, without its re-read.
    """
    try:
        report, plan = _check(doc, passphrase, sections, write_client)
    except (AttributeError, KeyError, OverflowError, TypeError) as exc:
        # A value of a kind the checks did not expect, such as a list where the
        # file has an object. Nothing has been written at this point.
        raise ValueError("the file is not laid out as a settings file (%s)" % exc)
    for name, step in plan:
        try:
            detail = step()
        except Exception as exc:
            raise Stopped("%s: %s" % (name, exc), report["applied"])
        report["applied"].append(name if not detail else "%s: %s" % (name, detail))
    return report


def _check(doc, passphrase, sections, write_client):
    """(report, plan): every section of the file checked, and the steps that
    write them, with nothing written yet."""
    doc = _check_doc(doc)
    want = set(sections) if sections else set(SECTIONS)
    unknown = want - set(SECTIONS)
    if unknown:
        raise ValueError("unknown sections: %s" % ", ".join(sorted(unknown)))
    secs = doc["sections"]
    secrets = None
    if doc.get("secrets") is not None:
        if not passphrase:
            raise ValueError("this file's API keys and notification endpoints are encrypted and need the passphrase")
        secrets = open_(passphrase, doc["secrets"])
        if not isinstance(secrets, dict):
            raise ValueError("the encrypted part of the file is not intact")
    report = {"applied": [], "skipped": [], "notes": []}
    plan = []

    # Check everything before writing anything.
    if "notifications" in want and isinstance(secs.get("notifications"), dict):
        conf = dict(secs["notifications"])
        if secrets is not None and "endpoints" in secrets:
            conf["endpoints"] = secrets["endpoints"]
        if doc.get("omitted") and not (secrets is not None and "endpoints" in secrets):
            conf["endpoints"] = bbnotify.load()["endpoints"]
            report["notes"].append("notification endpoints were not in the file (exported without a passphrase), so the existing ones are kept")
        elif isinstance(conf.get("endpoints"), list):
            # The file is the whole endpoint, so a blank token in it means none,
            # not "keep the one stored here".
            conf["endpoints"] = [dict(e, clear_token=True) if isinstance(e, dict) else e
                                 for e in conf["endpoints"]]
        rec = bbnotify.validate(conf)
        plan.append(("notifications", lambda r=rec: (bbnotify.store(r), None)[1]))
    if "quiet_hours" in want and isinstance(secs.get("quiet_hours"), dict):
        rec = bbquiet.validate(secs["quiet_hours"])
        plan.append(("quiet_hours", lambda r=rec: bbquiet._write(bbquiet.CONF, r)))
    if "warnings" in want and isinstance(secs.get("warnings"), dict):
        rec = _check_warnings(secs["warnings"])
        plan.append(("warnings", lambda r=rec: _save_warnings(r)))
    if "api_keys" in want:
        if secrets is not None and isinstance(secrets.get("api_keys"), dict):
            records = _check_key_records(secrets["api_keys"].get("records"))
            enabled = bool(secrets["api_keys"].get("enabled", True))
            plan.append(("api_keys", lambda r=records, e=enabled: _save_keys(r, e)))
        elif doc.get("omitted"):
            report["skipped"].append("api_keys: not in the file (exported without a passphrase)")
    if "recovery" in want and isinstance(secs.get("recovery"), dict):
        wd = secs["recovery"].get("watchdog")
        if not isinstance(wd, bool):
            raise ValueError("recovery.watchdog must be true or false")
        plan.append(("recovery", lambda v=wd: (bbrecover.save(v), None)[1]))
    if "doctor" in want and isinstance(secs.get("doctor"), dict):
        rec = bbdoctor.validate(secs["doctor"])
        plan.append(("doctor", lambda r=rec: (bbdoctor.save(r), None)[1]))
    if "mountpoints" in want and isinstance(secs.get("mountpoints"), dict):
        drives = secs["mountpoints"].get("drives")
        if not isinstance(drives, str) or bbmounts.letters(drives) != drives:
            raise ValueError("mountpoints.drives must be drive letters, D to Z")
        plan.append(("mountpoints", lambda d=drives: (bbmounts.save(d), None)[1]))
    if "wine" in want and isinstance(secs.get("wine"), dict):
        switches = secs["wine"].get("switches")
        if not isinstance(switches, dict) or not all(isinstance(v, bool) for v in switches.values()):
            raise ValueError("wine.switches must map switch names to true or false")
        here = {r["var"] for r in bbwine.registry()
                if not r["var"] == bbwine.DRIVES and bbwine.switch_state(r, bbwine.manifest()) == "available"}
        keep = {k: v for k, v in switches.items() if k in here}
        if len(keep) < len(switches):
            report["notes"].append("Wine switches this image's Wine does not carry were skipped: %s"
                                   % ", ".join(sorted(set(switches) - set(keep))))
        if keep:
            bbwine.check({k: "1" if v else "0" for k, v in keep.items()})
            plan.append(("wine", lambda k=keep: (bbwine.save(k), None)[1]))
    if "exclusions" in want and isinstance(secs.get("exclusions"), dict):
        rules = secs["exclusions"].get("rules")
        if not isinstance(rules, list):
            raise ValueError("exclusions.rules must be a list")
        if len(rules) > bbexclude.MAX_RULES:
            raise ValueError("at most %d managed rules" % bbexclude.MAX_RULES)
        checked = [bbexclude.normalise(r) for r in rules]    # every rule, before any write
        if bbexclude.load()["present"]:
            plan.append(("exclusions", lambda rs=checked: (bbexclude.save(rs), None)[1]))
        else:
            report["skipped"].append("exclusions: the client has not written its exclusions file yet")
    if "client" in want and isinstance(secs.get("client"), dict):
        values = secs["client"].get("settings") or {}
        if not isinstance(values, dict):
            raise ValueError("client settings must be an object")
        checked = {}
        for key, value in values.items():
            if key not in bbconfig.WRITABLE:
                raise ValueError("client setting %r is not one this container changes" % key)
            checked[key] = bbconfig._validate(key, value)[1]
        values = checked
        if values:
            if bbconfig.available():
                plan.append(("client", lambda v=values: _write_client(v, write_client or _write_one)))
            else:
                report["skipped"].append("client: no bzcli in this image")

    return report, plan


def _save_warnings(rec):
    with bbapi._mutate():
        try:
            waits = {k: v for k, v in bbdismiss.load()["keys"].items() if k.startswith(WAITS)}
        except (TypeError, ValueError):        # damaged, and about to be replaced
            waits = {}
        bbdismiss._write(dict(rec, keys=dict(rec["keys"], **waits)))
    return None


def _save_keys(records, enabled):
    with bbapi._mutate():
        bbapi._write(records)
    bbapi.set_enabled(enabled)
    return "%d key%s" % (len(records), "" if len(records) == 1 else "s")


def _write_one(key, value):
    return bbconfig.write(key, value, refresh=False)


def _holds(reading, key, value):
    """Whether the reading shows this setting at this value. None when it does
    not say. The client reports some numbers as text, so what it holds goes
    through the same check as the value did."""
    cur = ((reading or {}).get("settings") or {}).get(key)
    if cur is None:
        return None
    try:
        return bbconfig._validate(key, cur)[1] == value
    except ValueError:
        return False


def _write_client(values, write):
    """Write what differs from the client's settings, then read them back once.
    Every write and every path read is a Wine start of up to tens of seconds,
    and the page is waiting for the answer."""
    done, failed = [], []

    def put(keys):
        for key in keys:
            ok, detail = write(key, values[key])
            (done if ok else failed).append(key if ok else "%s (%s)" % (key, detail))

    held = bbconfig.cached()
    todo = [k for k, v in values.items() if not _holds(held, k, v)]
    put(todo)
    # The reading in hand can be a few minutes old, so a setting changed in the
    # client's own window since then was passed over above. The new one shows it.
    fresh = bbconfig.read(force=True)
    missed = [k for k, v in values.items() if k not in todo and _holds(fresh, k, v) is False]
    if missed:
        put(missed)
        bbconfig.read(force=True)
    out = "%d written" % len(done)
    same = len(values) - len(done) - len(failed)
    if same:
        out += ", %d already set" % same
    if failed:
        out += ", not written: " + ", ".join(failed)
    return out
