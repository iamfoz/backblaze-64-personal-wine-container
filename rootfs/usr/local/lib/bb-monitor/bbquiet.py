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
#
# Two things can be asked for once, without changing the schedule: a pause until
# a chosen time, and skipping one window. Both are kept in the same state file
# and not in quiet.json, because that file is exported and imported elsewhere.

import collections, datetime, json, os, re, sys, tempfile, threading, time

import bbapi

CONF = bbapi.DIR + "/quiet.json"
STATE = bbapi.DIR + "/quiet-state.json"
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")   # Python weekday(): Mon=0
SETTLE = 90        # seconds to let a pause take before judging whether it held
RETRY = 300        # seconds between resumes while the pause is still in force
SAVE_AGAIN = 60    # seconds before a state file that could not be written is tried again
START_UP = 600     # seconds startapp.sh can take to get the client's service up
MORNING = "07:00"  # the page's choice for the night, on the container's clock
AHEAD = 7 * 86400  # the furthest a one-off pause can reach, in seconds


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


def occurrences(conf, now):
    """Every (window, start_epoch, end_epoch) from a week back to two weeks
    ahead. Two, so that a weekly window still has a next time after the coming
    one is skipped. Local time, meaning the container's TZ, the zone the user
    set the times in."""
    today = datetime.date.fromtimestamp(now)
    day = datetime.timedelta(days=1)
    for w in conf.get("windows") or []:
        s, e = _hm(w["start"]), _hm(w["end"])
        for ahead in range(-8, 15):
            d = today + ahead * day
            if d.weekday() not in w["days"]:
                continue
            start = _at(d, s)
            end = _at(d if e > s else d + day, e)
            # A start inside the hour skipped in spring resolves an hour later,
            # which can be at or past the end. The window then keeps its length.
            if end <= start:
                end = start + ((e - s) % 1440) * 60
            yield w, start, end


def in_window(conf, now=None):
    """(window, start_epoch, end_epoch) for the window containing `now`, else
    (None, None, next_start_epoch or None)."""
    now = now if now is not None else time.time()
    all_ = list(occurrences(conf, now))
    for w, start, end in all_:
        if start <= now < end:
            return w, start, end
    return None, None, min((start for _, start, _ in all_ if start > now), default=None)


def next_at(hhmm, now):
    """The next time after `now` that the container's clock shows `hhmm`."""
    minutes = _hm(hhmm)
    today = datetime.date.fromtimestamp(now)
    for ahead in range(3):
        d = today + ahead * datetime.timedelta(days=1)
        # Asked for both ways, because in autumn one hour is shown twice and the
        # second may be the one still to come.
        both = [time.mktime((d.year, d.month, d.day, minutes // 60, minutes % 60, 0, 0, 0, dst))
                for dst in (1, 0)]
        shown = [t for t in both if _hm(_hhmm(t)) == minutes]
        # In spring one hour is not shown at all, and _at() lands just after it.
        later = [t for t in shown or [_at(d, minutes)] if t > now]
        if later:
            return min(later)
    return None


def asked_until(body, now=None):
    """The end of the one-off pause a request asks for: {"until": epoch},
    {"hours": n} or {"at": "HH:MM"} on the container's clock. The last two are
    worked out here because a browser's clock can be wrong or in another zone.
    Raises ValueError with a message for the page."""
    now = now if now is not None else time.time()
    if "at" in body:
        at = body["at"]
        if not isinstance(at, str) or not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", at):
            raise ValueError("Give the time as HH:MM.")
        return next_at(at, now)
    if "hours" in body:
        hours = body["hours"]
        if type(hours) is not int or not 1 <= hours <= AHEAD // 3600:
            raise ValueError("The number of hours must be from 1 to %d." % (AHEAD // 3600))
        return now + hours * 3600
    until = body.get("until")
    # type() and not isinstance(), because true is an int to Python. The last
    # test is for NaN and the infinities, which the JSON parser lets through.
    if type(until) not in (int, float) or until != until or until in (float("inf"), -float("inf")):
        raise ValueError("Give the time to pause until.")
    if until <= now:
        raise ValueError("That time has passed. Choose one that is still to come.")
    if until > now + AHEAD:
        raise ValueError("A pause can last up to 7 days. Choose an earlier time.")
    return until


def pause_words(now=None):
    """(title, until) for the pause held here, or None when it is not ours. The
    client's own record of it gives only its two-hour deadline, which is set again
    for as long as the pause lasts. Read from the saved state, so that the
    terminal monitor says the same as the pages."""
    st = Scheduler(None, log=lambda m: None, store=STATE).state(now=now)
    if not st["active"]:
        return None
    if st["pause_until"]:
        return "One-off pause", st["resumes_str"] if st["pause_into_window"] else st["pause_until_str"]
    if st["in_window"]:
        return "Paused for quiet hours", st["window_end_str"]
    return "The pause is over", None


# What decides whether the backup should be paused at one moment. `window` is the
# (window, start, end) that is open and not skipped, `one_off` the end of a pause
# asked for once, `skips` the [start, end] pairs that still stand for a window to
# come or one that is open, and `ahead` the occurrences that are not skipped.
Force = collections.namedtuple("Force", "window one_off skips ahead")


def _number(v):
    return type(v) in (int, float)


class Scheduler:
    """Drives the pause from the poll loop. observe() is called with each API
    payload while the client is running, so it can go uncalled for any length of
    time; `runner(name)` issues a whitelisted action and returns (ok, msg).
    `store` is the file that carries the pause over a restart. Without one the
    scheduler starts afresh.

    Requests from the pages arrive on other threads, so everything held here is
    changed under `lock`. bzcli runs and the state file is written after it is
    let go. `saving` is taken before `lock` and never inside it, so that two
    threads cannot write the file in the wrong order."""

    def __init__(self, runner, log=None, store=None):
        self.runner = runner
        self.log = log or (lambda m: sys.stderr.write("bb-monitor-web: quiet hours: %s\n" % m))
        self.active = False          # we set the current pause
        self.override_until = None   # a person resumed inside a window
        self.paused_until = None     # the client's deadline for the pause we set
        self.carried_at = None       # when a pause from the last run was taken over, 0 for none
        self.before = None           # that deadline while a newer pause waits for its first poll
        self.resumed_at = 0          # when the resume for our pause was last sent
        self.acted_at = 0
        self.last = None             # last action, for the page
        self.one_off = None          # the end of a pause asked for once
        self.one_off_no = 0          # counts them, so that a newer one can be told
        self.skips = []              # [start, end] of each window skipped
        self.cause = None            # why a pause that is not a window's will end
        self.resuming = 0            # resumes a person asked for that bzcli is still on
        self.todo = []               # actions decided on and not yet started
        self.lock = threading.Lock()
        self.saving = threading.Lock()
        self.store = store
        self.warned = False
        self.unsaved = None          # what the last write that failed was to save
        self.save_at = 0             # when to try that again, on the monotonic clock
        self._restore()
        self.kept = self._held()

    def _held(self):
        held = {"active": self.active, "paused_until": self.paused_until,
                "override_until": self.override_until}
        if self.one_off:
            held["one_off"] = self.one_off
        if self.skips:
            held["skips"] = self.skips
        return held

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
                c.get(k) if _number(c.get(k)) else None
                for k in ("paused_until", "override_until"))
            self.one_off = c.get("one_off") if _number(c.get("one_off")) else None
            skips = c.get("skips") if isinstance(c.get("skips"), list) else []
            self.skips = [s for s in skips
                          if isinstance(s, list) and len(s) == 2 and _number(s[0]) and _number(s[1])]

    def _keep(self):
        """Save what a restart must not lose, when it has changed."""
        with self.saving:
            with self.lock:
                held = self._held()
                if not self.store or held == self.kept:
                    return
            # Every poll comes here, so one that failed waits. A change does not.
            if held == self.unsaved and time.monotonic() < self.save_at:
                return
            try:
                _write(self.store, held)
                self.kept, self.unsaved = held, None
            except OSError as exc:
                self.unsaved, self.save_at = held, time.monotonic() + SAVE_AGAIN
                # Once only, and the pause goes ahead without it.
                if not self.warned:
                    self.warned = True
                    self.log("state cannot be saved (%s), so a restart now would forget the pause" % exc)

    def _in_force(self, conf, now):
        """The Force at `now`. A skip whose window has ended, or has been changed
        or removed since, matches nothing here and is dropped."""
        all_ = list(occurrences(conf, now)) if conf.get("enabled") else []
        skips = [s for s in self.skips
                 if s[1] > now and any(s == [start, end] for _, start, end in all_)]
        ahead = [o for o in all_ if o[2] > now and [o[1], o[2]] not in skips]
        # The upper limit is for a state file, or a clock, that is far out.
        one_off = self.one_off
        if one_off and not now < one_off <= now + AHEAD + 86400:
            one_off = None
        return Force(next((o for o in ahead if o[1] <= now), None), one_off, skips, ahead)

    def _skippable(self, f, now):
        """The occurrence the Skip button would skip, or None.

        With one skipped already it is only another that covers the same time.
        A second click must not reach on to the window after it."""
        if f.window:
            return f.window
        if f.skips:
            return next((o for o in (self._beside(f, s) for s in f.skips) if o), None)
        return min((o for o in f.ahead if o[1] > now), key=lambda o: o[1], default=None)

    def _beside(self, f, skipped):
        """An occurrence that covers some of a skipped one and still counts."""
        return next((o for o in f.ahead if o[1] < skipped[1] and o[2] > skipped[0]), None)

    def skip(self, conf=None, now=None):
        """Skip the rest of the window that is open, or else the next one."""
        with self.lock:
            conf = conf or load()
            now = now if now is not None else time.time()
            f = self._in_force(conf, now)
            o = self._skippable(f, now)
            if o:
                self.skips = f.skips + [[o[1], o[2]]]
            elif not f.skips:
                raise ValueError("There is no quiet hours window to skip.")
        self._keep()

    def pause_until(self, until, conf=None, now=None):
        """Pause once, from now to `until`. Returns whether that ended a skip,
        which it does when the pause covers some of the window skipped."""
        with self.lock:
            conf = conf or load()
            now = now if now is not None else time.time()
            f = self._in_force(conf, now)
            self.skips = [s for s in f.skips if s[0] >= until]
            self.one_off = until
            self.one_off_no += 1
            # The pause in force may have been ended by hand since the last poll.
            # Its deadline would have the next one take that for the end of this
            # pause. If it is still in force, that poll records it again. A resume
            # or an undo that comes first needs it back.
            if not self.resumed_at:
                self.before, self.paused_until = self.paused_until or self.before, None
            ended = len(self.skips) < len(f.skips)
        self._keep()
        return ended

    def undo(self, what=None):
        """Take back a skip, a one-off pause, or with no name both."""
        if what not in (None, "skip", "pause"):
            raise ValueError("what must be skip or pause")
        with self.lock:
            if what != "pause":
                self.skips = []
            if what != "skip":
                self.one_off = None
                self.paused_until = self.paused_until or self.before
        self._keep()

    def resume(self, run, conf=None, now=None):
        """Run a resume that a person asked for, and stop pausing on its account.

        `run` is the call to bzcli, which can take a minute. The poll loop decides
        nothing meanwhile, or it could see the pause gone, take that for a
        restart or for the client's deadline, and pause the backup again.
        """
        with self.lock:
            self.resuming += 1
            no = self.one_off_no
        ok = False
        try:
            ok, msg = run()
            return ok, msg
        finally:
            with self.lock:
                self.resuming -= 1
                if ok:
                    # A pause asked for while bzcli ran is the newer request.
                    newer = self.one_off if no != self.one_off_no else None
                    self._by_hand(conf or load(), now if now is not None else time.time())
                    if newer:
                        # The old pause is no longer ours, or the next poll would
                        # take its end for a resume by hand and drop this one.
                        self.one_off = newer
                        self._forget()
            self._keep()

    def _by_hand(self, conf, now):
        f = self._in_force(conf, now)
        self.one_off = None
        self.paused_until = self.paused_until or self.before
        if f.window:
            self.override_until = f.window[2]
        # Still ours until it is seen to have gone, so _release() asks again if
        # it has not. A pause that has been sent and not yet seen may land after
        # this resume, and then _release() has to send its own.
        if self.active and self.paused_until:
            self.resumed_at = now
        self.acted_at = now

    def observe(self, api, conf=None, now=None):
        if not api or not api.get("ok"):
            return None
        with self.lock:
            # Read under the lock, so that a skip made after a change to the
            # windows is never judged against the ones before it.
            conf = conf or load()
            now = now if now is not None else time.time()
            did = None if self.resuming else self._decide(api, conf, now)
        # On record before bzcli is asked, so a restart then still knows it.
        self._keep()
        with self.lock:
            todo, self.todo = self.todo, []
        for args in todo:
            threading.Thread(target=self._run, args=args, daemon=True).start()
        return did

    def _decide(self, api, conf, now):
        paused = bool(api.get("paused"))
        until = (api.get("pause") or {}).get("until")
        who = (api.get("pause_label") or {}).get("who")
        f = self._in_force(conf, now)
        self.skips, self.one_off, self.before = f.skips, f.one_off, None
        if who == "client":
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
        if f.window is None and f.one_off is None:
            self.override_until = None
            if self.active:
                self._release(self._over(f, conf, now), paused, until, now)
            return None
        # A backup started by hand holds the window off until it ends. It gives way
        # to a one-off pause, which is the newer request, and counts again after it.
        if f.window is None or now >= (self.override_until or 0):
            self.override_until = None
        if self.override_until and not f.one_off:
            if self.active:
                self._release(self.cause or "started by hand", paused, until, now)
            return "override"
        self.cause = None if f.window and not self.override_until else "one-off pause over"
        if self.resumed_at:
            self._forget()           # its resume is sent, so it may go at any moment
        if paused:
            # A pause that a person had set already becomes ours when they give it
            # an end, or nothing would start the backup at that time. Not while a
            # resume may still be on its way.
            if f.one_off and not self.active and who == "here" and now - self.acted_at >= SETTLE:
                self.active = True
            if self.active:
                self.paused_until = until or self.paused_until
            return "paused"
        if not self.active:
            if now - self.acted_at < SETTLE:
                return "settling"
            self._pause("window %s-%s started, pausing" % (f.window[0]["start"], f.window[0]["end"])
                        if f.window else "asked for once, pausing until %s" % _day_hhmm(f.one_off, now), now)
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
            # Before the client's deadline, so a person resumed it. That ends a
            # one-off pause, and holds a window off until it ends.
            self.one_off = None
            self._forget()
            if f.window:
                self.override_until = f.window[2]
                self.log("resumed by hand inside a window, not pausing again until %s"
                         % _hhmm(f.window[2]))
            else:
                self.log("resumed by hand, which ends the one-off pause")
            return "override"
        self._pause("the client resumed at its deadline, pausing again", now)
        return "repaused"

    def _over(self, f, conf, now):
        """Why the pause we hold is ending, for the log."""
        if any(s[0] <= now for s in f.skips):
            return "window skipped"
        return self.cause or ("window ended" if conf.get("enabled") else "disabled")

    def _pause(self, why, now):
        self.active, self.paused_until, self.carried_at = True, None, 0
        self._act("pause", why, now)

    def _forget(self):
        self.active, self.paused_until, self.before, self.resumed_at = False, None, None, 0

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
        """Leave the action for observe() to hand to a separate thread.

        The caller is the poll loop. `runner` is bzcli, which starts Wine cold
        and can take the better part of a minute, and a window boundary that
        stopped the clock on the page for that long looked like a wedge. The
        record is filled in with ok=None until the answer comes back.
        """
        self.acted_at = now
        self.last = {"action": name, "ok": None, "at": int(now), "why": why}
        self.todo.append((name, why, now))

    def _run(self, name, why, now):
        try:
            ok, msg = self.runner(name)
        except Exception as exc:      # nothing else in this thread catches it
            ok, msg = False, str(exc)
        with self.lock:
            self.last = {"action": name, "ok": ok, "at": int(now), "why": why}
        self.log("%s: %s -> %s" % (why, name, msg if ok else "FAILED: " + msg))

    def state(self, conf=None, now=None):
        """What the pages show. Decided by the same _in_force() as the pause. The
        *_str values are the container's wall clock, written out."""
        with self.lock:
            conf = conf or load()
            now = now if now is not None else time.time()
            f = self._in_force(conf, now)
            end = f.window and f.window[2]
            start = None if f.window else min((o[1] for o in f.ahead), default=None)
            override = None if f.one_off else self.override_until
            out = {"enabled": conf.get("enabled", False), "in_window": f.window is not None,
                   "window_end": int(end) if end else None,
                   "window_end_str": _hhmm(end) if end else None,
                   "next_start": int(start) if start else None,
                   "next_start_str": _day_hhmm(start, now) if start else None,
                   # A pause that a person has ended is only waiting to be gone.
                   "active": self.active and not override,
                   "override_until": int(override) if override else None,
                   "last": self.last}
            out.update(self._once(f, now))
            return out

    def _once(self, f, now):
        """The part of state() about a one-off pause and skipped windows."""
        o = self._skippable(f, now)
        skips = []
        for s in f.skips:
            beside = self._beside(f, s)
            skips.append({"start": int(s[0]), "end": int(s[1]), "text": self._span(s[0], s[1], now),
                          "beside": self._span(beside[1], beside[2], now) if beside else None})
        # Windows can meet or overlap the end of the pause and each other, so
        # follow them to the first moment that none of them covers. A window that
        # a person had started the backup in does not hold it after the pause.
        free = f.one_off
        held_off = bool(free and f.window and free < (self.override_until or 0))
        while free and not held_off:
            later = max((e for _, s, e in f.ahead if s <= free < e), default=None)
            if later is None:
                break
            free = later
        into = bool(f.one_off) and free != f.one_off
        # Beyond the days looked at, the end is not known.
        known = into and free < now + 13 * 86400
        return {"pause_until": int(f.one_off) if f.one_off else None,
                "pause_until_str": _day_hhmm(f.one_off, now) if f.one_off else None,
                "pause_into_window": into,
                "resumes_str": _day_hhmm(free, now) if known else None,
                # Right after a resume no pause is sent, because the client's files
                # may not show yet that the last one has gone.
                "settling": bool(f.one_off) and not self.active and now - self.acted_at < SETTLE,
                "skips": skips,
                "can_skip": None if not o else "this" if f.window else "other" if f.skips else "next",
                "morning": "today" if time.localtime(next_at(MORNING, now)).tm_yday
                           == time.localtime(now).tm_yday else "tomorrow"}

    @staticmethod
    def _span(start, end, now):
        return "%s to %s" % (_day_hhmm(start, now), _hhmm(end))
