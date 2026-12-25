# Outbound notifications: the container tells the user, on a device they carry,
# when the backup needs them.
#
# Everything here is detected already and shown on a page nobody has open. A
# safety freeze in one support thread was found by accident days later. The fix
# is a message to somewhere the user already looks.
#
# Two rules. An event fires once when its condition becomes true and once when
# it clears, never on every poll, and the conditions are remembered on disk so a
# service restart does not replay them. And nothing that names a file ever
# leaves the container: the skipped-files event carries a count and a reason,
# not a path.
#
# Two endpoint shapes cover most of the world. An ntfy topic URL takes the
# message as the body with the title in a header, and Gotify, Pushover-style
# bridges and Apprise accept that or the other: a webhook that receives JSON,
# which Home Assistant, Discord, Slack and anything scripted can take.
#
# Delivery is best effort: three attempts, then the failure is logged. There is
# no queue on disk. A stall notification an hour late is still useful, and one
# a week late is not.

import base64, ipaddress, json, os, secrets, socket, subprocess, sys, tempfile, threading, time
import urllib.error, urllib.parse, urllib.request

import bbapi

CONF = bbapi.DIR + "/notify.json"
STATE = bbapi.DIR + "/notify-state.json"

# Each service wants a different shape. ntfy takes the text as the body with the title
# in a header; the generic webhook gets everything as JSON; the named services get
# the fields they document; "custom" renders a JSON template the user writes, with
# placeholders, for anything not listed. A Pushbullet user found the gap: it needs
# {"type": "note", ...} and answers 400 to anything else.
KINDS = ("ntfy", "webhook", "pushbullet", "discord", "slack", "gotify", "custom")
TEMPLATES = {
    "pushbullet": '{"type": "note", "title": "{title}", "body": "{message}"}',
    "discord":    '{"content": "**{title}**\\n{message}"}',
    "slack":      '{"text": "*{title}*\\n{message}"}',
    "gotify":     '{"title": "{title}", "message": "{message}", "priority": {priority}}',
}
PLACEHOLDERS = ("title", "message", "event", "container", "build", "state", "time", "priority")
DEFAULT_URLS = {"pushbullet": "https://api.pushbullet.com/v2/pushes"}


def clean_label(s):
    """One bounded line. The label is written to the container log, which is the
    audit trail for the control routes, so an embedded newline in it could forge
    a line there."""
    return (s or "").replace("\r", " ").replace("\n", " ").strip()[:60]


def blocked_address(url):
    """The address this URL resolves to that the container will not send to, or
    None.

    An endpoint is the only place a person can make the container issue an
    outbound request with a body and headers they choose, so the addresses that
    mean "me" are closed: loopback, the link-local range that carries a cloud
    host's metadata service, and the unspecified address. Private LAN ranges
    stay open, because ntfy and Gotify are usually run on the LAN.

    A name that will not resolve is not a refusal. The send fails anyway,
    and refusing at save time would stop a person configuring an endpoint while
    the network is down.
    """
    host = ""
    try:
        host = urllib.parse.urlsplit(url).hostname or ""
    except ValueError:
        return None
    if not host:
        return None
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return None
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        # ::ffff:127.0.0.1 is loopback wearing an IPv6 shape.
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified:
            return str(ip)
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Stops at a redirect instead of following it. urllib follows one as a GET
    with no body, so the message is lost while the answer reads as delivered,
    and it sends the token on to an address blocked_address() never saw."""

    def redirect_request(self, *args):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _redirect_target(url, location):
    """Where a redirect pointed, for the log and the page. The far end chose the
    text, so it is kept to one bounded line, without a password. A query can hold
    a token, so it is only mentioned."""
    try:
        to = urllib.parse.urlsplit(urllib.parse.urljoin(url, location))
        shown = "%s://%s%s" % (to.scheme, to.netloc.rpartition("@")[2], to.path)
    except ValueError:
        return ""
    return "".join(c for c in shown if c.isprintable())[:200] \
        + (" (with the part after the ? not shown)" if to.query else "")


def _token_may_stay(old, new):
    """Whether a stored token may go to the new URL without being typed again:
    the same scheme, host and port, or the same host moving from http to https."""
    if old == new:
        return True
    try:
        a, b = urllib.parse.urlsplit(old), urllib.parse.urlsplit(new)
        ports = [u.port or (443 if u.scheme == "https" else 80) for u in (a, b)]
    except ValueError:
        return False
    if a.hostname != b.hostname:
        return False
    return (a.scheme == b.scheme and ports[0] == ports[1]) \
        or (a.scheme, b.scheme) == ("http", "https")


def render(template, values):
    """Fill {name} placeholders inside a JSON template. Strings are escaped as
    JSON string content, so a title with a quote in it stays valid JSON. Numbers
    go in bare, so {priority} can sit outside quotes."""
    out = template
    for k in PLACEHOLDERS:
        v = values.get(k)
        if isinstance(v, bool) or v is None:
            rep_ = "null" if v is None else ("true" if v else "false")
        elif isinstance(v, (int, float)):
            rep_ = str(v)
        else:
            rep_ = json.dumps(str(v))[1:-1]
        out = out.replace("{" + k + "}", rep_)
    return out

# (key, label, what it means, fires when it clears too)
EVENTS = (
    ("frozen",        "Safety freeze",
     "Backblaze has frozen the backup. Nothing is deleted.", True),
    ("skipped",       "Files skipped",
     "The client has given up on files. Fires when the count reaches the threshold.", True),
    ("stale",         "No completed backup",
     "No pass has completed within the limit set in the client's settings.", True),
    ("lostlock",      "Passes losing the four-hour lock",
     "Every backup pass aborts at the transmit step. Seen with client 10.0.3.1075 under Wine.", True),
    ("scanstop",      "Scan stopped at a directory",
     "The scanner cannot open a directory, so that disk's file list ends there. bb-doctor names it.", True),
    ("stalled",       "Backup stalled",
     "bb-health reports a HANG, a WEDGE or a DOWN.", True),
    ("noupload",      "Nothing uploaded for three hours",
     "Files are waiting and the backup is not paused or scanning. Held back while a stall is "
     "being reported and for three hours after. Off until you turn it on.", True),
    ("client_paused", "Paused by the client",
     "The client paused itself, for example during Backblaze maintenance.", True),
    ("completion",    "First backup complete", "The first backup has caught up.", False),
    ("milestone",     "Milestone",
     "A quarter, half, three quarters of the way, or the first terabyte.", False),
    ("build",         "Container updated",
     "The container is running a different build than it was.", False),
    ("recovery",      "Automatic recovery acted",
     "The watchdog stopped a stuck pass or cleared a stale lock, the service watch restarted "
     "bzserv, or bb-doctor --fix repaired something. The message says which.", False),
    ("client",        "Backblaze client updated",
     "The Backblaze client is running a different version than it was. The container's "
     "updater installs the newest client at every start, so a change here is what to "
     "line up with a backup that has started misbehaving.", False),
)
URGENT = ("frozen", "stalled")
# Off until a person turns it on, so an update does not start sending a message
# nobody asked for. A store saved before the event existed reads the same.
OFF_BY_DEFAULT = ("noupload",)
STALL_COVERS = 3 * 3600       # seconds after a stall clears that "noupload" is held back

RETRY_AFTER = (0, 5, 15)      # seconds before each attempt
TIMEOUT = 10
HEALTH_EVERY = 60             # seconds between bb-health runs for "stalled"
BB_HEALTH = "/usr/local/bin/bb-health"

_lock = threading.Lock()
_health = {"verdict": None, "at": 0}

# How each endpoint's last delivery went. A notification failing at three in the
# morning went to the container log, where nobody looks, and the Pushbullet endpoint
# that could not work was only found by pressing Test. Kept in memory rather than
# on disk: it describes this run of the service, and a stale verdict from before
# a restart would be worse than none.
_delivery = {}      # endpoint id -> {ok, detail, at, event}


def delivery_state():
    with _lock:
        return dict(_delivery)


def _record(ep, ok, detail, event):
    if not ep.get("id"):
        return
    with _lock:
        _delivery[ep["id"]] = {"ok": bool(ok), "detail": detail,
                               "at": int(time.time()), "event": event}


def default():
    return {"endpoints": [], "events": {k: k not in OFF_BY_DEFAULT for k, _, _, _ in EVENTS},
            "skipped_threshold": 1}


def load():
    try:
        with open(CONF, encoding="utf-8") as fh:
            c = json.load(fh)
    except (OSError, ValueError):
        return default()
    d = default()
    if isinstance(c, dict):
        # A part of the wrong type counts as missing. validate() reads this file
        # too, and would otherwise blame a good settings file for a damaged one here.
        eps, events = c.get("endpoints"), c.get("events")
        if isinstance(eps, list):
            d["endpoints"] = [e for e in eps if isinstance(e, dict) and isinstance(e.get("id") or "", str)]
        if isinstance(events, dict):
            d["events"].update({k: bool(v) for k, v in events.items() if k in d["events"]})
        try:
            d["skipped_threshold"] = max(1, int(c.get("skipped_threshold", 1)))
        except (TypeError, ValueError, OverflowError):
            pass
    return d


def _write(path, obj):
    os.makedirs(bbapi.DIR, exist_ok=True)
    bbapi._own_like_config(bbapi.DIR)
    fd, tmp = tempfile.mkstemp(dir=bbapi.DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, indent=2, sort_keys=True)
        os.chmod(tmp, 0o600)          # tokens live here in the clear, so owner only
        bbapi._own_like_config(tmp)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def validate(conf):
    """The record save() would store, with nothing written. Raises ValueError
    with a message for the page."""
    out = default()
    eps = conf.get("endpoints") or []
    if not isinstance(eps, list):
        raise ValueError("endpoints must be a list")
    # The page never sees a stored token, so a blank token on an endpoint it
    # already knows means "keep what is there", not "remove it". clear_token
    # removes it, and so does an auth of none on a kind that then sends no token.
    kept = {e["id"]: e for e in load()["endpoints"] if e.get("id")}
    for e in eps:
        if not isinstance(e, dict):
            raise ValueError("each endpoint must be an object")
        kind = (e.get("kind") or "").strip()
        url = (e.get("url") or "").strip()
        if kind not in KINDS:
            raise ValueError("endpoint kind must be one of %s" % ", ".join(KINDS))
        if not (url.startswith("http://") or url.startswith("https://")):
            raise ValueError("endpoint URL must start with http:// or https://")
        bad = blocked_address(url)
        if bad:
            raise ValueError("that URL resolves to %s, which is the container itself "
                             "or a link-local address" % bad)
        auth = (e.get("auth") or "none").strip()
        if auth not in ("none", "bearer", "basic"):
            raise ValueError("auth must be none, bearer or basic")
        template = (e.get("template") or "").strip() if kind == "custom" else ""
        if kind == "custom":
            if not template:
                raise ValueError("a custom endpoint needs a body template")
            sample = {k: (3 if k in ("priority", "time") else 'x"y') for k in PLACEHOLDERS}
            try:
                json.loads(render(template, sample))
            except ValueError:
                raise ValueError("the body template is not valid JSON once the placeholders are filled")
        token = (e.get("token") or "").strip()
        old = kept.get(e.get("id") or "") or {}
        if not token and old.get("token") and not e.get("clear_token") \
                and (auth != "none" or kind == "gotify"):
            if not _token_may_stay(old.get("url") or "", url):
                raise ValueError("the address of %s changed, so enter its token again or clear it"
                                 % (clean_label(e.get("label")) or kind))
            token = old["token"]
        rec = {"id": e.get("id") or secrets.token_hex(4),
               "label": clean_label(e.get("label")) or kind,
               "kind": kind, "url": url, "auth": auth,
               "token": token,
               "user": (e.get("user") or "").strip(), "template": template}
        out["endpoints"].append(rec)
    out["events"].update({k: bool(v) for k, v in (conf.get("events") or {}).items()
                          if k in out["events"]})
    try:
        out["skipped_threshold"] = max(1, int(conf.get("skipped_threshold", 1)))
    except (TypeError, ValueError, OverflowError):
        raise ValueError("skipped threshold must be a whole number")
    return out


def store(rec):
    """Write a record validate() returned."""
    with bbapi._mutate():
        _write(CONF, rec)
    return rec


def save(conf):
    """Validate and store. Raises ValueError with a message for the page."""
    return store(validate(conf))


def public(conf):
    """The configuration for display: tokens replaced by whether one is set."""
    c = json.loads(json.dumps(conf))
    state = delivery_state()
    for e in c["endpoints"]:
        e["has_token"] = bool(e.get("token"))
        e["token"] = ""
        e["last_delivery"] = state.get(e["id"])
    c["event_list"] = [{"key": k, "label": l, "does": d, "clears": c_}
                       for k, l, d, c_ in EVENTS]
    c["kinds"] = list(KINDS)
    c["placeholders"] = list(PLACEHOLDERS)
    c["default_urls"] = dict(DEFAULT_URLS)
    return c


# ---- what is true right now ------------------------------------------------------

# The same state as the file holds, kept here as well. observe() rebuilds its
# baseline from disk on every poll, so a store that cannot be written at all
# used to mean prev was always None and no event ever fired again, with nothing logged.
# Held in memory the failure degrades to "forgotten across a restart".
_state_mem = {}
_state_warned = False


def _state_load():
    try:
        with open(STATE, encoding="utf-8") as fh:
            st = json.load(fh)
            if isinstance(st, dict):
                return st
    except (OSError, ValueError):
        pass
    return dict(_state_mem)


def _state_save(st):
    global _state_warned
    _state_mem.clear()
    _state_mem.update(st)
    try:
        with bbapi._mutate():
            _write(STATE, st)
    except OSError as exc:
        # Once only. This runs on the poll loop, so a line per poll would be
        # 43,000 a day in the container log.
        if not _state_warned:
            _state_warned = True
            sys.stderr.write("bb-monitor-web: notification state cannot be saved (%s). "
                             "Events still fire but are forgotten on restart\n" % exc)


def health_verdict():
    """bb-health's first line, refreshed at most once a minute, in a separate thread
    so the poll loop never waits on a shell script."""
    now = time.time()
    with _lock:
        stale = now - _health["at"] > HEALTH_EVERY
        if stale:
            _health["at"] = now
    if stale:
        threading.Thread(target=_run_health, daemon=True).start()
    return _health["verdict"]


def _run_health():
    try:
        p = subprocess.run([BB_HEALTH], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=30)
        line = (p.stdout or b"").decode("utf-8", "replace").strip().splitlines()
    except (OSError, subprocess.TimeoutExpired):
        return                    # no answer, so the last one stands
    if line:
        with _lock:
            _health["verdict"] = line[0]


def conditions(api, health=None):
    """The current truth of each condition from an API payload."""
    kinds = {h.get("kind") for h in (api.get("health") or [])}
    sk = api.get("skipped_files") or {}
    pl = api.get("pause_label") or {}
    hv = health or ""
    return {
        "frozen": "frozen" in kinds,
        "skipped_total": int(sk.get("total") or 0),
        "stale": "stale" in kinds,
        "lostlock": "lostlock" in kinds,
        "scanstop": "scanstop" in kinds,
        "noupload": "noupload" in kinds,
        "stalled": hv.startswith("HANG") or hv.startswith("WEDGE") or hv.startswith("DOWN"),
        "client_paused": bool(api.get("paused")) and pl.get("who") == "client",
        "completion": bool(api.get("completion")),
        "milestones": sorted(m["key"] for m in (api.get("milestones") or [])),
        "build": api.get("build"),
        "client_version": (api.get("client") or {}).get("version"),
        "recovery_at": max([e["at"] for e in (api.get("recovery") or [])] or [0]),
        "recovery": api.get("recovery") or [],
        "health_line": hv or None,
    }


def observe(api, conf=None, deliver=None, now=None):
    """Compare the payload with what was last seen and fire what changed.

    Returns the list of events fired, for tests and for the log. The first
    observation records a baseline and fires nothing, except a build change
    against a build recorded before the restart.
    """
    if not api or not api.get("ok"):
        return []
    conf = conf or load()
    deliver = deliver or fire
    now = now or time.time()
    cur = conditions(api, health_verdict() if BB_HEALTH and os.path.exists(BB_HEALTH) else None)
    st = _state_load()
    prev = st.get("conditions")
    fired = []
    thr = conf["skipped_threshold"]
    cur_flags = {
        "frozen": cur["frozen"], "skipped": cur["skipped_total"] >= thr,
        "stale": cur["stale"], "stalled": cur["stalled"], "scanstop": cur["scanstop"],
        "lostlock": cur["lostlock"],
        "client_paused": cur["client_paused"], "completion": cur["completion"],
    }
    # bb-health runs beside the poll loop, so the first poll after a restart has
    # no verdict yet. That is not an OK, so a stall on record stands until one comes.
    if cur["health_line"] is None:
        cur_flags["stalled"] = bool((prev or {}).get("stalled"))
    # A stall is one reason for nothing being uploaded, and its own message says
    # more. Once it clears, uploads have three hours to start again before this is
    # said as well. One already sent before the stall stands.
    cleared = (prev or {}).get("stall_cleared") or 0
    if (prev or {}).get("stalled") and not cur_flags["stalled"]:
        cleared = int(now)
    covered = conf["events"].get("stalled") and not (prev or {}).get("noupload") \
        and (cur_flags["stalled"] or 0 <= now - cleared < STALL_COVERS)
    cur_flags["noupload"] = cur["noupload"] and not covered
    if prev is not None:
        labels = {k: (l, d, c) for k, l, d, c in EVENTS}
        for key, on in cur_flags.items():
            was = bool(prev.get(key))
            if not conf["events"].get(key):
                continue
            if on and not was:
                fired.append((key, labels[key][0], _message(key, cur, api)))
            elif was and not on and labels[key][2]:
                fired.append((key, labels[key][0] + " cleared", _cleared(key, cur, thr)))
        if conf["events"].get("milestone"):
            seen = set(prev.get("milestones") or [])
            for m in (api.get("milestones") or []):
                if m["key"] not in seen:
                    fired.append(("milestone", "Milestone", m["label"] + "."))
        if conf["events"].get("build") and prev.get("build") and cur["build"] \
                and prev.get("build") != cur["build"]:
            fired.append(("build", "Container updated",
                          "Now running build %s (was %s)." % (cur["build"], prev["build"])))
        # Same shape as the build change: a version recorded before the restart
        # against the one running now. The reading comes from bzcli, which is
        # not asked until the client is up, so an absent version is treated
        # as unknown.
        if conf["events"].get("client") and prev.get("client_version") and cur["client_version"] \
                and prev.get("client_version") != cur["client_version"]:
            fired.append(("client", "Backblaze client updated",
                          "Now running Backblaze client %s (was %s)."
                          % (cur["client_version"], prev["client_version"])))
        # Each recovery action once, by its timestamp against the last one seen.
        if conf["events"].get("recovery") and prev.get("recovery_at") is not None:
            for e in cur["recovery"]:
                if e["at"] > prev["recovery_at"]:
                    fired.append(("recovery", "Automatic recovery acted", "%s: %s" % (e["source"], e["text"])))
    now_conditions = dict(cur_flags, milestones=cur["milestones"], build=cur["build"],
                          client_version=cur["client_version"], recovery_at=cur["recovery_at"],
                          stall_cleared=cleared)
    # Only when something moved. Written on every poll this was 43,000 atomic
    # replaces a day on the user's appdata share, each one taking the store lock
    # that key creation and use also want, for a record that had not changed.
    if now_conditions != prev:
        st["conditions"] = now_conditions
        st["seen"] = int(now)
        _state_save(st)
    for key, title, message in fired:
        deliver(conf, key, title, message, api)
    return fired


def _message(key, cur, api):
    if key == "frozen":
        return ("Backblaze has safety-frozen this backup. Nothing is deleted. Open the "
                "Status tab for what to do and what not to do.")
    if key == "skipped":
        sk = api.get("skipped_files") or {}
        reason = (sk.get("top_reason") or "").replace("_", " ").lower()
        return "%d files skipped and not backed up%s." % (
            cur["skipped_total"], (" (%s)" % reason) if reason else "")
    if key == "stale":
        d = api.get("last_backup_days")
        return "No completed backup for %s days." % (int(d) if d is not None else "several")
    if key == "lostlock":
        return ("Every backup pass is losing the client's four-hour lock, so none of them completes, "
                "even though large files may still be uploading. Run bb-doctor for what to do.")
    if key == "scanstop":
        return ("The scanner cannot open a directory, so that disk's file list stops there and files "
                "after it are not backed up. Run bb-doctor to see which.")
    if key == "noupload":
        return ("Nothing has been uploaded for at least three hours, although files are waiting and the "
                "backup is not paused or scanning. Run bb-doctor to look for the cause.")
    if key == "stalled":
        return "bb-health: %s" % (cur["health_line"] or "stall")
    if key == "client_paused":
        pl = api.get("pause_label") or {}
        until = (" Until %s." % pl["until_str"]) if pl.get("until_str") else ""
        return "%s. %s%s" % (pl.get("title", "Paused by the client"), pl.get("detail", ""), until)
    if key == "completion":
        c = api.get("completion") or {}
        days = c.get("days")
        return "The first backup has caught up%s." % (
            (" after %d days" % days) if days else "")
    return key


def _cleared(key, cur, threshold):
    # The event ends when the count is under the threshold, which is not always none.
    if key == "skipped" and cur["skipped_total"]:
        n = cur["skipped_total"]
        return "%d file%s still skipped, below your threshold of %d." % (
            n, " is" if n == 1 else "s are", threshold)
    return {"frozen": "The backup is no longer frozen.",
            "skipped": "No files are skipped any more.",
            "stale": "A backup pass has completed.",
            "lostlock": "Backup passes are getting past the four-hour lock again.",
            "scanstop": "The scanner no longer stops at a directory it cannot open.",
            "noupload": "The wait has ended. Something was uploaded, or something else now explains it, "
                        "such as a pause, a scan, a restart or another warning.",
            "stalled": "bb-health reports OK again.",
            "client_paused": "The client has resumed."}.get(key, key + " cleared")


# ---- delivery --------------------------------------------------------------------

def fire(conf, key, title, message, api=None):
    """Send to every endpoint, each in a separate thread, and log the outcome."""
    payload = {"container": socket.gethostname(), "build": (api or {}).get("build"),
               "event": key, "title": title, "message": message,
               "time": int(time.time()),
               "state": (api or {}).get("state")}
    for ep in conf.get("endpoints") or []:
        threading.Thread(target=_deliver, args=(ep, key, title, message, payload),
                         daemon=True).start()


# How the detail of a redirected send starts.
REDIRECTED = "redirected to "


def _deliver(ep, key, title, message, payload):
    last, tries = None, 0
    for wait in RETRY_AFTER:
        tries += 1
        if wait:
            time.sleep(wait)
        ok, detail = send_once(ep, key, title, message, payload)
        if ok:
            sys.stderr.write("bb-monitor-web: notified %s (%s): %s\n"
                             % (ep.get("label"), ep.get("kind"), title))
            _record(ep, True, detail, key)
            return True
        last = detail
        # The same answer comes back every time, and a receiver that redirects to
        # a result page has already taken the message: a retry sends it twice.
        if detail.startswith(REDIRECTED):
            break
    sys.stderr.write("bb-monitor-web: notification to %s failed after %d attempts: %s\n"
                     % (ep.get("label"), tries, last))
    _record(ep, False, last, key)
    return False


def _quiet_detail(ep, reason, said):
    """What a delivery record says, with the reason kept to the container log.

    The record is read back from the page, so it is where the remote's
    answer could be read by whoever can reach /manage/. A person debugging their
    endpoint gets the full reason from the log, where it was always going.
    """
    sys.stderr.write("bb-monitor-web: notify %s (%s): %s\n"
                     % (ep.get("label"), ep.get("kind"), reason))
    return said


def send_once(ep, key, title, message, payload):
    """One attempt. (ok, detail). Never raises."""
    try:
        # Again here and not only at save time: a name that resolved to the LAN
        # when the endpoint was stored can resolve to loopback later, and a
        # store written by hand never passed save() at all.
        bad = blocked_address(ep.get("url") or "")
        if bad:
            return False, "refused: %s is not a permitted destination" % bad
        headers = {"User-Agent": "bb-monitor-web"}
        if ep.get("auth") == "bearer" and ep.get("token"):
            headers["Authorization"] = "Bearer " + ep["token"]
        elif ep.get("auth") == "basic" and ep.get("token"):
            cred = "%s:%s" % (ep.get("user", ""), ep["token"])
            headers["Authorization"] = "Basic " + base64.b64encode(cred.encode()).decode()
        kind = ep.get("kind") or "webhook"
        priority = 5 if key in URGENT else 3
        if kind == "ntfy":
            headers.update({"Title": title.encode("ascii", "replace").decode(),
                            "Priority": str(priority), "Tags": "backblaze"})
            body = message.encode("utf-8")
        else:
            headers["Content-Type"] = "application/json"
            if kind == "gotify" and ep.get("token"):
                headers["X-Gotify-Key"] = ep["token"]     # Gotify-specific header
            template = TEMPLATES.get(kind) or (ep.get("template") if kind == "custom" else None)
            if template:
                values = dict(payload, title=title, message=message, priority=priority)
                body = render(template, values).encode("utf-8")
            else:
                # The generic shape, with "body" alongside "message" because that
                # is the other name a receiver tends to look for.
                body = json.dumps(dict(payload, body=message)).encode("utf-8")
        req = urllib.request.Request(ep["url"], data=body, headers=headers, method="POST")
        with _opener.open(req, timeout=TIMEOUT) as resp:
            # The status code stays out of the detail: it is recorded and read
            # back through GET /manage/notify, and a code per host is a probe of
            # whatever the URL points at. The container log keeps the number.
            if 200 <= resp.status < 300:
                return True, "delivered"
            return False, _quiet_detail(ep, "HTTP %d" % resp.status, "rejected by the endpoint")
    except urllib.error.HTTPError as exc:
        # The one answer that is passed on, because the address is what the
        # person needs to put in the URL box.
        to = _redirect_target(ep["url"], exc.headers.get("Location") or "") \
            if exc.code in (301, 302, 303, 307, 308) and exc.headers.get("Location") else ""
        if to:
            said = (REDIRECTED + "%s, which is not followed. If the message did not arrive, "
                    "use that address as the URL" % to)
            return False, _quiet_detail(ep, "HTTP %d, %s" % (exc.code, said), said)
        return False, _quiet_detail(ep, "HTTP %d" % exc.code, "rejected by the endpoint")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return False, _quiet_detail(ep, str(exc), "not reachable")


def test(ep_id, conf=None):
    """A test message to one endpoint, synchronously. (ok, detail)."""
    conf = conf or load()
    for ep in conf["endpoints"]:
        if ep["id"] == ep_id:
            ok, detail = send_once(ep, "test", "Backblaze 64 test",
                             "If you can read this, notifications work.",
                             {"container": socket.gethostname(), "event": "test",
                              "title": "Backblaze 64 test", "time": int(time.time()),
                              "message": "If you can read this, notifications work."})
            _record(ep, ok, detail, "test")
            return ok, detail
    return False, "no such endpoint"
