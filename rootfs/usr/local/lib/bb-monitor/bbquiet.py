# Quiet hours: pause windows on a weekly schedule.
#
# The client has a schedule, but it is a backup schedule and not a pause
# schedule, and it lives in a window that renders badly under Wine. This is the
# API's existing pause control, run on a clock. It uses only the two
# whitelisted verbs: pause at the start of a window, backup-now at the end.
#
# The client's own pause carries a deadline of about two hours and then resumes
# by itself. Inside a window the scheduler re-issues the pause when that happens,
# and logs it. A resume the user asked for is different: it holds
# until the window ends. The two are told apart by the deadline the client
# recorded. A resume after it came from the client, and one before it came
# from a person.
#
# What the scheduler holds is also kept on disk, because a restart inside a window
# is an ordinary event, an image update being the usual one. While it was held in
# memory only, a restart left the pause in force after the window had ended, and
# paused a backup that a person had started.

import datetime, json, os, re, sys, tempfile, threading, time

import bbapi

CONF = bbapi.DIR + "/quiet.json"
STATE = bbapi.DIR + "/quiet-state.json"
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")   # Python weekday(): Mon=0
SETTLE = 90        # seconds to let a pause take before judging whether it held
RETRY = 300        # seconds between resumes while the pause is still in force
START_UP = 600     # seconds startapp.sh can take to get the client's service up
_lock = threading.Lock()


def default():
    return {"enabled": False, "windows": []}


def load():
    try:
        with open(CONF, encoding="utf-8") as fh:
            c = json.load(fh)
    except (OSError, ValueError):
        return default()
    if not isinstance(c, dict):
        return default()
    return {"enabled": bool(c.get("enabled")),
            "windows": [w for w in (c.get("windows") or []) if _valid(w)]}


def _hm(s):
    h, m = s.split(":")
    h, m = int(h), int(m)
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError
    return h * 60 + m


def _valid(w):
    try:
        days = sorted({int(d) for d in w.get("days", [])})
        return bool(days) and all(0 <= d <= 6 for d in days) \
            and _hm(w["start"]) != _hm(w["end"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def _write(path, rec):
    with bbapi._mutate():
        os.makedirs(bbapi.DIR, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=bbapi.DIR)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(rec, fh, indent=2)
            os.chmod(tmp, 0o600)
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
    ws = conf.get("windows") or []
    if not isinstance(ws, list):
        raise ValueError("windows must be a list")
    out = []
    for w in ws:
        if not isinstance(w, dict):
            raise ValueError("each window must be an object")
        try:
            days = sorted({int(d) for d in w.get("days", [])})
            start, end = w["start"].strip(), w["end"].strip()
            _hm(start); _hm(end)
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ValueError("a window needs days and start/end times as HH:MM")
        if not days or any(d < 0 or d > 6 for d in days):
            raise ValueError("days must be 0 (Monday) to 6 (Sunday)")
        if _hm(start) == _hm(end):
            raise ValueError("a window cannot start and end at the same time")
        out.append({"days": days, "start": start, "end": end})
    return {"enabled": bool(conf.get("enabled")), "windows": out}


def save(conf):
    """Validate and store. Raises ValueError with a message for the page."""
    rec = validate(conf)
    _write(CONF, rec)
    return rec


def _at(day, minutes):
    """Local epoch for `minutes` past midnight on `day`, a datetime.date.

    Every boundary is built this way rather than by adding seconds to a
    midnight, because the two days a year the local day is 23 or 25 hours long
    are exactly the days seconds arithmetic lands an hour off the wall clock the
    user typed. tm_isdst=-1 lets the C library pick the offset in force then.
    """
    return time.mktime((day.year, day.month, day.day,
                        minutes // 60, minutes % 60, 0, 0, 0, -1))


def clock(now=None):
    """The container's clock for the page: now, the zone and its offset now.

    A TZ that names no zone file is run as UTC by the C library, which then
    reports a made-up abbreviation for it. So TZ is only the zone's name when
    the file is there, and says UTC when it looks like a name and is not.
    """
    now = now if now is not None else time.time()
    t = time.localtime(now)
    tz = os.environ.get("TZ", "").lstrip(":")
    zone = t.tm_zone
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+)*", tz):
        if os.path.isfile("/usr/share/zoneinfo/" + tz):
            zone = tz
        elif "/" in tz or tz.isalpha():
            zone = "UTC"
    return {"now": now, "zone": zone, "utc_offset": t.tm_gmtoff}


def _hhmm(epoch):
    """The container's wall clock at `epoch`. The page prints this as it is,
    because a browser knows neither the zone nor when its clocks change."""
    return time.strftime("%H:%M", time.localtime(epoch))


def _day_hhmm(epoch, now):
    """The same with the day in front, and the date once the day alone could
    be read as this week's."""
    t = time.localtime(epoch)
    far = epoch - now >= 6 * 86400
    return DAYS[t.tm_wday] + (time.strftime(" %d %b", t) if far else "") + " " + _hhmm(epoch)


def in_window(conf, now=None):
    """(window, start_epoch, end_epoch) for the window containing `now`, else
    (None, None, next_start_epoch or None). Local time, meaning the container's
    TZ, the zone the user set the times in."""
    now = now if now is not None else time.time()
    today = datetime.date.fromtimestamp(now)
    best_next = None
    day = datetime.timedelta(days=1)
    for w in conf.get("windows") or []:
        s, e = _hm(w["start"]), _hm(w["end"])
        # The occurrence that started most recently on each listed weekday,
        # looking back a week, plus the next one ahead for the "next change".
        for back in range(0, 8):
            d = today - back * day
            if d.weekday() not in w["days"]:
                continue
            start = _at(d, s)
            end = _at(d if e > s else d + day, e)
            # A start inside the hour skipped in spring resolves an hour later,
            # which can be at or past the end. The window then keeps its length.
            if end <= start:
                end = start + ((e - s) % 1440) * 60
            if start <= now < end:
                return w, start, end
        for ahead in range(0, 8):
            d = today + ahead * day
            if d.weekday() not in w["days"]:
                continue
            start = _at(d, s)
            if start > now and (best_next is None or start < best_next):
                best_next = start
    return None, None, best_next


class Scheduler:
    """Drives the pause from the poll loop. observe() is called with each API
    payload while the client is running, so it can go uncalled for any length of
    time; `runner(name)` issues a whitelisted action and returns (ok, msg).
    `store` is the file that carries the pause over a restart. Without one the
    scheduler starts afresh."""

    def __init__(self, runner, log=None, store=None):
        self.runner = runner
        self.log = log or (lambda m: sys.stderr.write("bb-monitor-web: quiet hours: %s\n" % m))
        self.active = False          # we set the current pause
        self.override_until = None   # a person resumed inside a window
        self.paused_until = None     # the client's deadline for the pause we set
        self.carried_at = None       # when a pause from the last run was taken over, 0 for none
        self.resumed_at = 0          # when the resume for our pause was last sent
        self.acted_at = 0
        self.last = None             # last action, for the page
        self.store = store
        self.warned = False
        self._restore()
        self.kept = self._held()

    def _held(self):
        return {"active": self.active, "paused_until": self.paused_until,
                "override_until": self.override_until}

    def _restore(self):
        """What the last run was holding. A file that is missing or makes no
        sense reads as nothing."""
        if not self.store:
            return
        try:
            with open(self.store, encoding="utf-8") as fh:
                c = json.load(fh)
        except (OSError, ValueError):
            return
        if isinstance(c, dict):
            self.active = c.get("active") is True
            self.paused_until, self.override_until = (
                c.get(k) if type(c.get(k)) in (int, float) else None
                for k in ("paused_until", "override_until"))

    def _keep(self):
        """Save what a restart must not lose, when it has changed."""
        held = self._held()
        if not self.store or held == self.kept:
            return
        self.kept = held
        try:
            _write(self.store, held)
        except OSError as exc:
            # Once only, and the pause goes ahead without it.
            if not self.warned:
                self.warned = True
                self.log("state cannot be saved (%s), so a restart will forget the pause" % exc)

    def observe(self, api, conf=None, now=None):
        conf = conf or load()
        now = now if now is not None else time.time()
        if not api or not api.get("ok"):
            return None
        did = self._decide(api, conf, now)
        self._keep()
        return did

    def _decide(self, api, conf, now):
        paused = bool(api.get("paused"))
        until = (api.get("pause") or {}).get("until")
        w, start, end = in_window(conf, now)
        if (api.get("pause_label") or {}).get("who") == "client":
            self._forget()           # the client has paused itself, which is not ours to end
        if self.carried_at is None:
            # The first payload since the service started. A pause from the last
            # run is ours while it is still the one in force, and the client's
            # deadline says which that is.
            if self.active and paused and self.paused_until in (None, until):
                self.carried_at = now
            else:
                self.carried_at = 0
                self._forget()
        if w is None or not conf.get("enabled"):
            self.override_until = None
            if self.active:
                self._release("window ended" if conf.get("enabled") else "disabled",
                              paused, until, now)
            return None
        # Inside a window.
        if self.resumed_at:
            self._forget()           # its resume is sent, so it may go at any moment
        if self.override_until and now < self.override_until:
            return "override"
        self.override_until = None
        if paused:
            if self.active:
                self.paused_until = until or self.paused_until
            return "paused"
        if not self.active:
            if now - self.acted_at < SETTLE:
                return "settling"
            self._pause("window %s-%s started, pausing" % (w["start"], w["end"]), now)
            return "paused-now"
        # We set a pause and it is no longer in force.
        if now - self.acted_at < SETTLE:
            return "settling"
        if self.paused_until and now < self.paused_until - 60:
            if now - self.carried_at < START_UP:
                # Whether the client keeps a pause when it starts is not
                # documented, so this may be the restart and not a person.
                self._pause("the pause from before the restart has gone, pausing again", now)
                return "repaused"
            # Before the client's deadline, so a person resumed it. Hold off
            # until the window ends.
            self.override_until = end
            self._forget()
            self.log("resumed by hand inside a window, not pausing again until %s"
                     % time.strftime("%H:%M", time.localtime(end)))
            return "override"
        self._pause("the client resumed at its deadline, pausing again", now)
        return "repaused"

    def _pause(self, why, now):
        self.active, self.paused_until, self.carried_at = True, None, 0
        self._act("pause", why, now)

    def _forget(self):
        self.active, self.paused_until, self.resumed_at = False, None, 0

    def _release(self, why, paused, until, now):
        """Start the backup again, and keep asking while our pause is in force.

        bzcli can fail or time out, so what counts is the pause being gone. One
        with another deadline was set since, by a person or by the client, and is
        not ours to end.
        """
        if self.resumed_at:
            if not paused or until != self.paused_until:
                self._forget()
                return
            if now - self.resumed_at < RETRY:
                return
            why += ", still paused"
        elif not paused and now - self.acted_at < SETTLE:
            return                   # a pause just sent would land after the resume
        if paused:
            self.resumed_at, self.paused_until = now, until
        else:
            self._forget()
        self._act("backup-now", why + ", resuming", now)

    def _act(self, name, why, now):
        """Hand the action to a separate thread.

        The caller is the poll loop. `runner` is bzcli, which starts Wine cold
        and can take the better part of a minute, and a window boundary that
        stopped the clock on the page for that long looked like a wedge. The
        record is filled in with ok=None until the answer comes back.
        """
        self.acted_at = now
        with _lock:
            self.last = {"action": name, "ok": None, "at": int(now), "why": why}
        self._keep()
        threading.Thread(target=self._run, args=(name, why, now), daemon=True).start()

    def _run(self, name, why, now):
        try:
            ok, msg = self.runner(name)
        except Exception as exc:      # nothing else in this thread catches it
            ok, msg = False, str(exc)
        with _lock:
            self.last = {"action": name, "ok": ok, "at": int(now), "why": why}
        self.log("%s: %s -> %s" % (why, name, msg if ok else "FAILED: " + msg))

    def state(self, conf=None, now=None):
        conf = conf or load()
        now = now if now is not None else time.time()
        w, start, end = in_window(conf, now)
        with _lock:
            last = self.last
        # Outside a window in_window returns the next start in the third slot,
        # so only publish it as an end when there is a window to end.
        return {"enabled": conf.get("enabled", False), "in_window": w is not None,
                "window_end": int(end) if w else None,
                "window_end_str": _hhmm(end) if w else None,
                "next_start": None if w else (int(end) if end else None),
                "next_start_str": None if w or not end else _day_hhmm(end, now),
                "active": self.active,
                "override_until": int(self.override_until) if self.override_until else None,
                "last": last}
