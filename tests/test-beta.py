#!/usr/bin/env python3
"""Tests for the beta overlay: key store, file-name gate, settings whitelist,
log parsing, quiet hours, notifications and dismissed warnings.

Nothing in the former beta overlay (now in rootfs) was covered before this. The cases below are the ones
where a silent regression costs something real. A scope check that stops
enforcing hands a read-only key the pause verb. A gap in strip_file_names()
puts the names of someone's files on a key that was never granted them. The
parsers are pure functions of a fixture string and each of them has been wrong
at least once already: the dedup row lost every file whose name contains " - ",
the chunk counter froze at whatever the last burst reached, and the first
terabyte was announced over a gauge reading 931.3 GB.

Nothing here touches /config. Every module constant that hard-codes a path is
repointed at a temporary tree first, which is how the container's own paths are
stood up on a development machine.

Run:  python3 tests/test-beta.py
"""
import calendar, contextlib, importlib.util, io, itertools, json, os, re, shutil, subprocess, sys, tempfile, threading, time, types
import urllib.error
from importlib.machinery import SourceFileLoader

# The modules under test are imported from the tree that ships in the image, so
# without this the run leaves __pycache__ directories inside rootfs, which
# then land in the build context.
sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
BETA = os.path.join(HERE, "..", "rootfs", "usr", "local")
LIB = os.path.join(BETA, "lib", "bb-monitor")
sys.path.insert(0, LIB)

FIX = tempfile.mkdtemp(prefix="bb-test-beta-")

FAIL = []
XPASS = []


def ok(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAIL.append(msg)


def raises(fn, *args, **kw):
    """True when the call raises ValueError, which is the whole vocabulary the
    validators and the key store use to refuse something."""
    try:
        fn(*args, **kw)
    except ValueError:
        return True
    return False


# ---- the key store ------------------------------------------------------------------
# Repointed before bbnotify and bbquiet are imported: both build their file
# names out of bbapi.DIR at import time.
import bbapi

bbapi.DIR = os.path.join(FIX, "bb-api")
bbapi.KEYS = bbapi.DIR + "/keys.json"
bbapi.LOCK = bbapi.DIR + "/.lock"
bbapi.SETTINGS = bbapi.DIR + "/settings.json"

read_rec, read_secret = bbapi.create("read only", ["read"])
pause_rec, pause_secret = bbapi.create("pauser", ["control:pause"])

ok(bbapi.verify(read_secret, "read") == (True, read_rec["id"]),
   "a read key passes its own scope")
ok(bbapi.verify(read_secret, "control:pause") == (False, read_rec["id"]),
   "a read-only key is refused on a control scope")
ok(bbapi.verify(read_secret, "control:backup-now") == (False, read_rec["id"]),
   "a read-only key is refused on the other control scope")
ok(bbapi.verify(read_secret, None) == (True, read_rec["id"]),
   "scope None means any valid key, so the key still passes")

# A tuple is any-of, which is how the tools routes admit either diagnose scope.
ok(bbapi.verify(pause_secret, ("control:backup-now", "control:pause"))
   == (True, pause_rec["id"]), "a tuple scope admits a key holding either one")
ok(bbapi.verify(pause_secret, ("report", "diagnose")) == (False, pause_rec["id"]),
   "a tuple scope refuses a key holding none of them")

# The key id is public and is returned on a failure so the attempt can
# be logged, but the secret never is. A wrong secret must not authenticate whatever
# the id says.
forged = "bb64_%s_%s" % (read_rec["id"], "A" * 43)
ok(bbapi.verify(forged, "read") == (False, read_rec["id"]),
   "a wrong secret fails and reports the key id it claimed")
ok(bbapi.verify("bb64_%s_%s" % ("f" * 8, "A" * 43), "read") == (False, "f" * 8),
   "an unknown key id fails")
ok(bbapi.verify("not-a-key", "read") == (False, None),
   "an unparseable key reports no id at all")
ok(bbapi.verify("", "read") == (False, None) and bbapi.verify(None, "read") == (False, None),
   "an absent key fails without touching the store")

rev_rec, rev_secret = bbapi.create("doomed", ["read"])
ok(bbapi.verify(rev_secret, "read")[0], "a fresh key authenticates")
bbapi.revoke(rev_rec["id"])
ok(bbapi.verify(rev_secret, "read") == (False, rev_rec["id"]), "a revoked key is refused")

# int(days * 86400) with a small enough number is zero seconds, so the key is
# already past its expiry the moment it exists. That beats sleeping in a test.
exp_rec, exp_secret = bbapi.create("stale", ["read"], expires_in_days=1e-9)
ok(exp_rec["expires"] is not None, "an expiring key records an expiry")
ok(bbapi.verify(exp_secret, "read") == (False, exp_rec["id"]), "an expired key is refused")
ok([r for r in bbapi.listing() if r["id"] == exp_rec["id"]][0]["state"] == "expired",
   "the listing calls it expired rather than active")
ok(exp_rec["id"] not in [r["id"] for r in bbapi.active()],
   "an expired key does not keep the surface alive")

# expand() is the door every scope goes through on the way in. "diagnose" being
# a group as well as a permission would turn a request for the check-only scope
# into permission to run bb-doctor --fix, which writes to the prefix.
ok(bbapi.expand(["diagnose"]) == ["diagnose"],
   "expand(diagnose) does not add diagnose:repair")
ok("diagnose:repair" not in bbapi.expand(["diagnose", "read"]),
   "diagnose alongside another scope still does not add the repair scope")
ok(bbapi.expand(["control"]) == ["control:backup-now", "control:pause"],
   "expand(control) is the two control verbs and nothing else")
ok(bbapi.expand(["read"]) == ["read"], "read is not a group, so it does not add read:files")
dia_rec, dia_secret = bbapi.create("checker", ["diagnose"])
ok(dia_rec["scopes"] == ["diagnose"], "what is stored is the explicit list")
ok(bbapi.verify(dia_secret, "diagnose:repair") == (False, dia_rec["id"]),
   "a diagnose key cannot run the repair verb")
ok(raises(bbapi.create, "bad", ["read", "invent"]), "an unknown permission is refused")
ok(raises(bbapi.create, "bad", []), "a key with no permission is refused")

# The store sits on the user's appdata share and holds key hashes, so the
# directory is the service's alone. _mutate() tightens it on every write rather
# than _write(), because quiet hours and the endpoints create it first.
os.chmod(bbapi.DIR, 0o755)
with bbapi._mutate():
    pass
ok(oct(os.stat(bbapi.DIR).st_mode & 0o777) == "0o700",
   "_mutate() tightens the key directory to 0700")
ok(oct(os.stat(bbapi.KEYS).st_mode & 0o777) == "0o600", "the key file is owner-only")

# bb-apikey runs as root through `docker exec`, and the service does not. A lock
# left with root's ownership stops the service saving anything. The owner is
# faked, as this suite may itself run as either.
_owned, _own_before = [], bbapi._own_like_config
bbapi._own_like_config = _owned.append
with bbapi._mutate():
    ok(bbapi.LOCK in _owned, "_mutate() gives the lock the owner of /config before the store is used")
bbapi._own_like_config = _own_before

# A lock that cannot be opened. A directory in its place stops root as well,
# which a file mode would not.
_lock_before = bbapi.LOCK
bbapi.LOCK = os.path.join(FIX, "lock-is-a-directory")
os.mkdir(bbapi.LOCK)
try:
    bbapi.set_enabled(True)
    _lock_err = None
except OSError as exc:
    _lock_err = exc
ok(type(_lock_err).__name__ == "StoreError" and bbapi.LOCK in str(_lock_err) and "chown" in str(_lock_err),
   "a lock that cannot be opened is reported with the file and the repair: %r" % _lock_err)
_cli = subprocess.run([sys.executable, "-c",
    "import sys; sys.dont_write_bytecode = True; sys.path.insert(0, sys.argv[1])\n"
    "import bbapi, os; bbapi.DIR = sys.argv[2]; bbapi.LOCK = sys.argv[3]\n"
    "src = open(sys.argv[4]).read(); sys.argv = ['bb-apikey', 'create', '--label', 'x', '--scope', 'read']\n"
    "exec(compile(src, 'bb-apikey', 'exec'), {'__name__': '__main__'})",
    LIB, bbapi.DIR, bbapi.LOCK, os.path.join(BETA, "bin", "bb-apikey")], capture_output=True, text=True)
ok(_cli.returncode == 1 and _cli.stderr.startswith("bb-apikey: Cannot save") and "Traceback" not in _cli.stderr,
   "and bb-apikey prints that rather than a traceback")
bbapi.LOCK = _lock_before

# The switch is the other half of the gate: a key that would otherwise pass is
# refused while the API is off, and /api/v1 answers 404 rather than 403.
bbapi.set_enabled(False)
ok(bbapi.verify(read_secret, "read") == (False, read_rec["id"]),
   "a valid key is refused while the API switch is off")
ok(not bbapi.live(), "the surface is not live with the switch off")
bbapi.set_enabled(True)
ok(bbapi.verify(read_secret, "read")[0], "the same key passes again once the switch is on")

# A label is written to the container log, which is the audit trail for the
# control routes, so a newline in it could forge a line there.
long_rec, _ = bbapi.create("a" * 200 + "\nbb-monitor-web: key deadbeef ran pause: ok", ["read"])
ok(len(long_rec["label"]) == 60 and "\n" not in long_rec["label"],
   "a key label is one bounded line")


# ---- the file-name gate on /api/v1/status -------------------------------------------
# bb-monitor-web is a script rather than a module, and its name has a dash in it,
# so it is loaded by path. Loaded under any name but __main__ it defines its
# functions and starts neither the poll thread nor the server.
_web_path = os.path.join(BETA, "bin", "bb-monitor-web")
_spec = importlib.util.spec_from_loader("bbweb", SourceFileLoader("bbweb", _web_path))
bbweb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bbweb)

# A save that cannot take the lock used to drop the connection, and the page
# had nothing to show. Over a real socket, since the answer is what is at issue.
import http.client
_srv = bbweb.ThreadingHTTPServer(("127.0.0.1", 0), bbweb.Handler)
_srv.handle_error = lambda *a: None         # the old behaviour is a traceback here
threading.Thread(target=_srv.serve_forever, daemon=True).start()
bbapi.LOCK = os.path.join(FIX, "lock-is-a-directory")
try:
    _con = http.client.HTTPConnection("127.0.0.1", _srv.server_address[1], timeout=10)
    with contextlib.redirect_stderr(io.StringIO()):
        try:
            _con.request("POST", "/manage/keys/enabled", '{"enabled": true}', {"X-Requested-With": "bb64"})
            _res = _con.getresponse()
            _answer = (_res.status, json.loads(_res.read()).get("error", ""))
        except (OSError, http.client.HTTPException) as exc:
            _answer = (None, repr(exc))
finally:
    bbapi.LOCK = _lock_before
    _srv.shutdown()
    _srv.server_close()
ok(_answer[0] == 500 and "lock-is-a-directory" in _answer[1],
   "a save that cannot take the lock answers 500 with the reason: %r" % (_answer,))

# A page's script finds an element by its id, and gets the first one that has it.
# On the Status page the copy button and the count below it were both "summary",
# so with files skipped the count was written over the button.
for _name in ("KEYS_HTML", "SETTINGS_HTML", "STATUS_HTML", "TOOLS_HTML", "INDEX_HTML"):
    _page = getattr(bbweb, _name)
    _sought = set(re.findall(r"getElementById\('([\w-]+)'\)", _page))
    _twice = sorted(i for i in _sought
                    if len(re.findall(r'(?<![\w-])id="%s"' % re.escape(i), _page)) > 1)
    ok(_sought and not _twice, "%s: an id its script looks up is on one element (%r)" % (_name, _twice))
    # A box with no style of its own is white with black text on every theme.
    if 'type="password"' in _page:
        ok(re.search(r"input\[type=text\],input\[type=password\]\{[^}]*background:var\(--bg\)", _page),
           "%s: a password box takes the theme's colours, as a text box does" % _name)
    # The browser draws the clock in a time box, in black unless told the box is dark.
    if 'type="time"' in _page:
        ok(re.search(r"input\[type=time\][^{}]*\{[^}]*color-scheme:dark", _page),
           "%s: a time box tells the browser it is dark, so its clock can be seen" % _name)
_backgrounds = re.findall(r"--bg:#([0-9a-f]{6})", bbweb.THEME_CSS)
ok(_backgrounds and all(max(bytes.fromhex(b)) < 0x60 for b in _backgrounds),
   "every theme has a dark background, as the time boxes say (%s)" % ", ".join(_backgrounds))

payload = {
    "ok": True, "rate_bytes_per_sec": 12345,
    "files": [{"name": "tax return 2019.pdf", "pct": 12}],
    "skipped_list": [{"path": "C:\\Jane\\payslip.pdf", "reason": "cannot_read"}],
    "skipped_files": {"total": 120, "top_reason": "cannot_read"},
    "activity": {"state": "Transmitting", "file": "D:\\Music\\Artist - Track.mp3"},
    "client": {"drive_selection": {"D:\\": {"backed_up": True}},
               "excluded_dirs": ["d:\\photos of anna\\"],
               "license": {"status": "billing_active"}},
    "per_volume": [
        {"guid": "{9f1c-0000}", "path": "D:\\", "bytes": 12, "files": 3},
        {"guid": "{aa}", "path": "/mnt/user/Photos of Anna", "bytes": 5, "files": 1},
        {"guid": "{bb}", "path": "e:", "bytes": 1, "files": 1},
    ],
}
stripped = bbweb.strip_file_names(payload)

ok(stripped["files"] is None, "the in-flight file list is dropped")
ok(stripped["skipped_list"] is None, "the skipped list is dropped")
ok(stripped["activity"]["file"] is None, "the activity file name is dropped")
ok(stripped["activity"]["state"] == "Transmitting", "the activity state survives")
ok(stripped["client"]["drive_selection"] is None, "the drive selection is dropped")
ok(stripped["client"]["excluded_dirs"] is None, "the exclusion list is dropped")
ok(stripped["client"]["license"]["status"] == "billing_active",
   "the licence reading survives, naming nobody")
ok(stripped["skipped_files"]["total"] == 120,
   "the skipped count survives: how much is not backed up, without saying what")
ok(payload["files"] is not None and payload["activity"]["file"],
   "the caller's own payload is not mutated")

rows = stripped["per_volume"]
ok(all("guid" not in r for r in rows), "no per_volume row carries a guid")
ok(all(("path" in r) for r in rows), "every per_volume row still has a path field")
ok([r["path"] for r in rows] == ["D:", None, "E:"],
   "a drive root survives uppercased and anything longer becomes null")
ok([r["bytes"] for r in rows] == [12, 5, 1], "the per-drive numbers survive")
# The whole point of the strip is that no path fragment reaches the caller.
blob = json.dumps(stripped)
for term in ["Photos of Anna", "payslip", "tax return", "Artist - Track", "9f1c"]:
    ok(term not in blob, "'%s' does not survive the strip" % term)


# ---- the client-settings whitelist ---------------------------------------------------
import bbconfig

bbconfig.BZCLI = os.path.join(FIX, "no-such-bzcli.exe")

# WRITABLE is the only door. Anything that decides what is backed up is outside
# it, and a request naming one must not reach an argv at all.
_argv_seen = []
bbconfig._run = lambda args: (_argv_seen.append(args) or (True, "set", ""))
for key in ("bzdirfilter_add", "excludefiletypes_add", "backup_schedule_type",
            "lock_PEK", "lock_schedule", "lock_exclusion", ""):
    ok(raises(bbconfig.write, key, "anything"), "write() refuses %r" % key)
    ok(raises(bbconfig.preview, key, "anything"), "preview() refuses %r" % key)
ok(not _argv_seen, "a refused key never reaches an argv")

check_int = bbconfig.WRITABLE["num_backup_threads"]["check"]
ok(check_int(1) == 1 and check_int(100) == 100, "_int_in accepts both ends of its range")
ok(check_int("4") == 4, "_int_in takes the string a form field sends")
ok(raises(check_int, 0) and raises(check_int, 101), "_int_in refuses either side of its range")
ok(raises(check_int, "four") and raises(check_int, None) and raises(check_int, "4; rm -rf /"),
   "_int_in refuses what is not a whole number")
ok(raises(bbconfig.WRITABLE["net_throttle"]["check"], 10001),
   "the throttle ceiling is enforced too")

ok(bbconfig._bool(True) is True and bbconfig._bool(False) is False, "_bool passes a real bool")
ok(bbconfig._bool("true") is True and bbconfig._bool("True") is True,
   "_bool accepts true in either case")
ok(bbconfig._bool("1") is True and bbconfig._bool("0") is False, "_bool accepts 1 and 0")
ok(bbconfig._bool("false") is False and bbconfig._bool("FALSE") is False,
   "_bool accepts false in either case")
ok(raises(bbconfig._bool, "maybe") and raises(bbconfig._bool, "") and raises(bbconfig._bool, "2"),
   "_bool refuses what is neither")
ok(bbconfig._bool("yes") is True and bbconfig._bool("on") is True
   and bbconfig._bool("no") is False and bbconfig._bool("off") is False,
   "_bool reads yes/no and on/off as well, and its message says so")

# The hostname is the one free-text setting, and it becomes half of an argv
# element. A value starting with a dash would make bzcli read it as a flag.
ok(bbconfig._hostname("FozStore") == "FozStore", "a plain hostname passes")
ok(bbconfig._hostname("  Foz Store 2  ") == "Foz Store 2", "surrounding space is trimmed")
ok(raises(bbconfig._hostname, "-rf"), "a value starting with a dash is refused")
ok(raises(bbconfig._hostname, "--print"), "so is a long option")
ok(raises(bbconfig._hostname, "") and raises(bbconfig._hostname, "x" * 65),
   "an empty or over-long hostname is refused")
ok(raises(bbconfig._hostname, "a;b") and raises(bbconfig._hostname, "a$(id)")
   and raises(bbconfig._hostname, "a\nb"), "shell and newline characters are refused")

_argv_seen[:] = []
okw, _ = bbconfig.write("num_backup_threads", "4")
ok(okw and _argv_seen == [["configure", "-v", "num_backup_threads=4"]],
   "a whitelisted key reaches bzcli as one validated argv element")
_argv_seen[:] = []
bbconfig.write("net_auto_throttle", "1")
ok(_argv_seen[0][-1] == "net_auto_throttle=true",
   "a bool is normalised to the client's own spelling before it is sent")

sel = bbconfig.drive_selection({"drive_filters": [
    {"dir": "d:\\", "whichfiles": "all"},
    {"dir": "E:\\", "whichfiles": "none"},
    {"dir": "d:\\photos\\raw\\", "whichfiles": "none"},
    {"dir": "", "whichfiles": "all"},
    "not a dict",
]})
ok(sorted(sel) == ["D:\\", "E:\\"], "drive_selection reads root entries only")
ok(sel["D:\\"]["backed_up"] is True, "a root set to all is backed up")
ok(sel["E:\\"]["backed_up"] is False,
   "a root set to none is not, which is the state behind 'No files are selected'")
ok(bbconfig.drive_selection({"drive_filters": []}) is None, "no filters means no answer")
ok(bbconfig.excluded_dirs({"drive_filters": [
    {"dir": "E:\\", "whichfiles": "none"},
    {"dir": "d:\\photos\\raw\\", "whichfiles": "none"},
    {"dir": "d:\\", "whichfiles": "all"},
]}) == ["E:\\", "d:\\photos\\raw\\"], "excluded_dirs is every entry set to none")

# One sweep at a time. Each path is a Wine start, so four callers arriving on a
# cold cache used to run twenty of them at once on a container short of memory.
_calls = []
_calls_lock = threading.Lock()


def _slow_run(args):
    with _calls_lock:
        _calls.append(args[-1])
    time.sleep(0.2)                       # a Wine start, compressed
    return True, '{"status": "billing_active"}', ""


bbconfig._run = _slow_run
bbconfig.available = lambda: True
bbconfig._cache = {"at": 0, "data": None, "error": None, "started": 0}
_results = []
_threads = [threading.Thread(target=lambda: _results.append(bbconfig.read())) for _ in range(4)]
for t in _threads:
    t.start()
for t in _threads:
    t.join()
ok(len(_calls) == len(bbconfig.PATHS),
   "four concurrent read()s run one sweep, not four (%d bzcli starts for %d paths)"
   % (len(_calls), len(bbconfig.PATHS)))
ok(len({id(r) for r in _results}) == 1, "all four callers get the same sweep's reading")
_before = len(_calls)
bbconfig.read()
ok(len(_calls) == _before, "a read inside the TTL costs no bzcli start")
bbconfig.read(force=True)
ok(len(_calls) == _before + len(bbconfig.PATHS), "force=True runs a full sweep")


# ---- the log parsers -----------------------------------------------------------------
import bbdata

# The row's separator is " - " and so is part of this file's name, so the
# name has to come off the fixed prefix rather than off the last separator.
bbdata.RPTLOG = os.path.join(FIX, "rptlog")
os.makedirs(bbdata.RPTLOG, exist_ok=True)
ROW = ("2026-09-06 01:02:56 -  small  - throttle x  -  -  dedup - 0 bytes - "
       "D:\\Music\\Artist - Track.mp3\n")
# Both the UTC day file and the local day file, because the rows are UTC-stamped
# and the client's naming convention for the file is not established.
for mday in {time.gmtime().tm_mday, time.localtime().tm_mday}:
    with open(os.path.join(bbdata.RPTLOG, "%02d.log" % mday), "w", encoding="utf-8") as fh:
        fh.write(ROW)
bbdata._dedup_cache = {"key": None, "names": {}}
names = bbdata.dedup_names()
ok(list(names) == ["Artist - Track.mp3"],
   "a dedup row keeps a file name that contains the row's own separator")
ok(names.get("Artist - Track.mp3") == "01:02:56", "the row's time comes back with it")
rows = [{"small": True, "name": "Artist - Track.mp3"}, {"small": True, "name": "other.mp3"}]
bbdata.mark_dedup(rows)
ok(rows[0].get("dedup") is True and not rows[1].get("dedup"),
   "mark_dedup flags only the file the report names")

# The chunk counter is measured against now. Measured against the newest line in
# the tail it froze at whatever the last burst reached and stayed there for hours
# after uploads stopped, and the modular arithmetic let a line a day old count.
_saved = {n: getattr(bbdata, n) for n in
          ("tail_log", "read", "scan_procs", "client_state", "activity",
           "mem_info", "memory_by_process", "backup_totals", "time")}


class _PinnedClock:
    """The time module with time() pinned, so gather()'s idea of now can be put
    where a test needs it. Everything else is the real module: gather formats
    stamps with it as well as reading the clock."""

    def __init__(self, at):
        self._at = at

    def time(self):
        return self._at

    def __getattr__(self, name):
        return getattr(time, name)


def _push(line):
    return ("2026-09-09 %s - Leaving bztrans_thread_push which_threadStr=00 "
            "elapsedSec=1 numBytes=1048576 bytes" % line)


def _hms(sod):
    sod %= 86400
    return "%02d:%02d:%02d" % (sod // 3600, (sod % 3600) // 60, sod % 60)


def _chunks(lines, at):
    """gather()'s chunks-a-minute figure for a fixed log tail and a fixed now."""
    bbdata.tail_log = lambda n=800: "\n".join(lines) + "\n"
    bbdata.read = lambda p: ""
    bbdata.scan_procs = lambda: (0, [], False, False)
    bbdata.client_state = lambda: (None, None)
    bbdata.activity = lambda: None
    bbdata.mem_info = lambda t: {}
    bbdata.memory_by_process = lambda limit=5: []
    bbdata.backup_totals = lambda *a, **k: None
    bbdata.time = _PinnedClock(at)
    try:
        return bbdata.gather(None)["chunks"]
    finally:
        bbdata.time = _saved["time"]


NOON = calendar.timegm((2026, 9, 9, 12, 0, 0, 0, 0, 0))     # 12:00:00 UTC
noon_sod = 12 * 3600
ok(_chunks([_push(_hms(noon_sod - i)) for i in (50, 40, 30, 20, 10)], NOON) == 5,
   "five completions inside the last minute count five")
ok(_chunks([_push(_hms(noon_sod - 3600 - i)) for i in (50, 40, 30, 20, 10)], NOON) == 0,
   "the same five an hour later count nothing")
ok(_chunks([_push(_hms(noon_sod - (23 * 3600 + 59 * 60)))], NOON) == 0,
   "a line most of a day old does not count as a line a minute old")
ok(_chunks([_push(_hms(noon_sod - 61)), _push(_hms(noon_sod - 59))], NOON) == 1,
   "the window is the last sixty seconds and no more")

# Just past UTC midnight the recent lines are stamped on the other side of it.
MIDNIGHT = calendar.timegm((2026, 9, 9, 0, 0, 20, 0, 0, 0))  # 00:00:20 UTC
ok(_chunks([_push("23:59:50"), _push("23:59:55"), _push("00:00:05")], MIDNIGHT) == 3,
   "completions either side of midnight all count as recent")
ok(_chunks([_push("23:58:00")], MIDNIGHT) == 0,
   "a line two minutes before midnight does not")
for _n, _v in _saved.items():
    setattr(bbdata, _n, _v)

# The completed table counts a split file's parts from the thread slots. A slot
# is a file named for the thread (bzt_003_bzt.xml) and rewritten for every push
# on it, so a slot that had finished one part and started the next of the same
# film inside one poll interval looked unchanged and the part went uncounted.
# Every film on a live container came out short: 59/60, 57/60, 55/60.
_FILM = "D:\\film.mkv"
_PART = 10485760
_FSIZE = 60 * _PART - 100                     # 60 parts, the last one short


def _slot_xml(started, sha):
    fields = ["v"] * 8 + [sha, "0", "0", "0", str(_PART), _FILM]
    hexline = ("\t".join(fields) + "\n").encode().hex()
    return ('<bzt numBytes_to_send_in_shm="%d" gmt_started="%s" which_thread="3" '
            'hex_encoded_bz_done_line="%s"/>' % (_PART, started, hexline))


def _done_line(hms):
    return ("2026-09-09 %s - Leaving bztrans_thread_push - very successful first_attempt, "
            "which_threadStr=03 elapsedSec=8, numBytes=%d bytes (10 MBytes), kBitsPerSec=10000"
            % (hms, _PART))


_slot = {}
_lines = []
_getsize = os.path.getsize


def _poll(slot_xml, lines, at):
    _slot["bzt_003_bzt.xml"] = slot_xml
    _lines[:] = lines
    bbdata.scan_procs = lambda: ((1, ["bzt_003_bzt.xml"], False, True) if slot_xml
                                 else (0, [], False, True))
    bbdata.read = lambda path: _slot.get(os.path.basename(path), "") \
        if path.endswith("_bzt.xml") else ""
    bbdata.tail_log = lambda n=800: "\n".join(_lines) + "\n"
    bbdata.client_state = lambda: (None, None)
    bbdata.activity = lambda: None
    bbdata.mem_info = lambda t: {}
    bbdata.memory_by_process = lambda limit=5: []
    bbdata.backup_totals = lambda *a, **k: None
    bbdata.time = _PinnedClock(at)
    os.path.getsize = lambda path: _FSIZE if path.endswith("/film.mkv") else _getsize(path)
    try:
        bbdata.gather(None)
    finally:
        bbdata.time = _saved["time"]
        os.path.getsize = _getsize


def _film_row():
    return next((r for r in bbdata._recent if r.get("chunked") and r["name"] == "film.mkv"), None)


bbdata._inflight = {}
del bbdata._recent[:]
del getattr(bbdata, "_pending", [])[:]
_L0 = _done_line("11:59:00")
_poll(_slot_xml("20260909120000", "aaa"), [_L0], NOON)
ok(_film_row() is None, "a part still in flight is not a completed part")
# Part A finished and part B began and finished between polls, and the slot now
# carries part C. Two completion lines landed for thread 3.
_LA, _LB = _done_line("12:00:08"), _done_line("12:00:16")
_poll(_slot_xml("20260909120016", "ccc"), [_L0, _LA, _LB], NOON + 18)
_r = _film_row()
ok(_r is not None and _r["done"] == 2 and _r["total"] == 60,
   "a slot reused for the next part of the same film counts both parts (%r)" % ((_r and (_r["done"], _r["total"])),))
ok(_r is not None and _r["bytes"] == 2 * _PART, "and their bytes")
# Part C ended but its line has not reached the log yet.
_poll(None, [_L0, _LA, _LB], NOON + 26)
ok(_film_row()["done"] == 2 and len(getattr(bbdata, "_pending", [])) == 1,
   "a push gone before its line lands is held over, not lost")
_LC = _done_line("12:00:24")
_poll(None, [_L0, _LA, _LB, _LC], NOON + 28)
ok(_film_row()["done"] == 3 and not getattr(bbdata, "_pending", []),
   "and counted on the poll its line arrives (%d/60)" % _film_row()["done"])
_poll(None, [_L0, _LA, _LB, _LC], NOON + 30)
ok(_film_row()["done"] == 3, "a line already counted is not counted again")
bbdata._inflight = {}
del bbdata._recent[:]
for _n, _v in _saved.items():
    setattr(bbdata, _n, _v)

# The ETA is what is left, divided by the speed of the last ten transfers. A
# transfer's own length is not what it cost when others ran beside it: with six
# at a time the ETA came out six times too long. A film sent across midnight UTC
# was put down as a day's work, and one that waited out a pause was charged for
# the wait. Uploads are simulated here at 1 MB/s each, so the truth is known.
_MB = 1048576
# The monitor only reads. It used to append every large file's full path to a log
# in /tmp that nothing trimmed or read.
_opened_to_write = []


def _reading_only(path, mode="r", *a, **kw):
    if set(mode) & set("wax+"):
        _opened_to_write.append(path)
        return io.StringIO()
    return open(path, mode, *a, **kw)


bbdata.open = _reading_only
_AFTER_ETA = ("_eta_trend", "milestones", "progress_history", "completion", "first_backup")


def _simulate(files, slots, seconds, start=12 * 3600, pause=(0, 0)):
    """The ETA's lowest and highest value over a run, as multiples of the truth,
    and the longest time any film on the completed list says it took. A file
    over 100 MB is sent in parts, as the client does it. `start` is the second
    of the day in UTC. `pause` is the second it begins and its length."""
    midnight = calendar.timegm((2026, 9, 9, 0, 0, 0, 0, 0, 0))
    left = 10 ** 12
    sizes, xml, lines, running, ratios, longest = {}, {}, [], {}, [], 0

    def pushes():
        for name, size in files:
            sizes[name] = size
            part = _PART if size > 100 * _MB else size
            for at in range(0, size, part):
                yield name, min(part, size - at), part

    kept = {n: getattr(bbdata, n) for n in _AFTER_ETA}
    for n in _AFTER_ETA:
        setattr(bbdata, n, lambda *a, **k: None)
    bbdata.scan_procs = lambda: (len(xml), sorted(xml), False, True)
    bbdata.read = lambda path: xml.get(os.path.basename(path), "")
    bbdata.tail_log = lambda n=800: "\n".join(lines[-60:]) + "\n"
    bbdata.client_state = lambda: (None, None)
    bbdata.activity = lambda: None
    bbdata.mem_info = lambda t: {}
    bbdata.memory_by_process = lambda limit=5: []
    bbdata.backup_totals = lambda *a, **k: {"total": 2 * left, "done": left, "pct": 50.0}
    os.path.getsize = lambda path: sizes.get(path.rsplit("/", 1)[-1], 0)
    bbdata._inflight = {}
    del bbdata._recent[:], bbdata._pending[:]
    bbdata._completed_hist.clear()
    queue = pushes()
    try:
        for now in range(seconds):
            for n in range(1, slots + 1):
                slot = "bzt_%03d_bzt.xml" % n
                if n in running and now >= running[n][1]:
                    began, end, size = running.pop(n)
                    del xml[slot]
                    lines.append("2026-09-09 %s - Leaving bztrans_thread_push - very successful "
                                 "first_attempt, which_threadStr=%02d elapsedSec=%d, numBytes=%d "
                                 "bytes (%d MBytes), kBitsPerSec=8000"
                                 % (_hms(start + now), n, end - began, size, size // _MB))
                if n not in running and not pause[0] <= now < sum(pause):
                    name, size, part = next(queue)
                    running[n] = (now, now + size // _MB, size)
                    done_line = "\t".join(["v"] * 8 + ["%d.%d" % (now, n), "0", "0", "0",
                                                      str(part), "D:\\" + name]) + "\n"
                    xml[slot] = ('<bzt numBytes_to_send_in_shm="%d" gmt_started="%s" which_thread="%d" '
                                 'hex_encoded_bz_done_line="%s"/>'
                                 % (size, time.strftime("%Y%m%d%H%M%S", time.gmtime(midnight + start + now)),
                                    n, done_line.encode().hex()))
            if now % 2 == 0:
                bbdata.time = _PinnedClock(midnight + start + now)
                got = bbdata.gather(None)
                if got["backup"]["eta_samples"] == 10:
                    ratios.append(got["backup"]["eta_seconds"] / (left / (slots * _MB)))
                longest = max([longest] + [r["last"] - r["first"] for r in got["recent"] if r["chunked"]])
    finally:
        bbdata.time = _saved["time"]
        os.path.getsize = _getsize
        for n, v in kept.items():
            setattr(bbdata, n, v)
    return min(ratios), max(ratios), longest


def _whole():
    return (("img%d.jpg" % i, 40 * _MB) for i in itertools.count())


def _films():
    return (("film%d.mkv" % i, 300 * _MB) for i in itertools.count())


def _mixed():
    return (("film%d.mkv" % i, 300 * _MB) if i % 6 == 0 else
            ("doc%d.pdf" % i, (10 + 13 * i % 70) * _MB) for i in itertools.count())


for _what, _files, _slots, _secs_run, _more in (
        ("one file at a time", _whole(), 1, 1200, {}),
        ("six files at a time", _whole(), 6, 600, {}),
        ("films and documents together, six at a time", _mixed(), 6, 1200, {}),
        ("films across midnight UTC", _films(), 6, 1500, {"start": 86400 - 700}),
        ("a film that waits out half an hour's pause", _films(), 6, 3300, {"pause": (620, 1800)})):
    _low, _high, _longest = _simulate(_files, _slots, _secs_run, **_more)
    ok(0.9 < _low and _high < 1.1,
       "ETA, %s: %.2f to %.2f times the truth" % (_what, _low, _high))
    if "start" in _more:
        ok(0 < _longest < 120, "and a film sent across midnight shows the time it took (%d s)" % _longest)
ok(not _opened_to_write, "nothing the monitor does on a poll writes a file: %r" % _opened_to_write[:2])
del bbdata.open
bbdata._inflight = {}
del bbdata._recent[:]
bbdata._completed_hist.clear()
for _n, _v in _saved.items():
    setattr(bbdata, _n, _v)

# Two files in different folders often share a name (backup.zip, disk.img). The
# second was taken for the end of the first and never listed or timed. The rows
# are fed one part a poll on one thread, with the client's chunk list beside them.
_LF = os.path.join(FIX, "largefile")
_lf_before, bbdata.LFDIR = bbdata.LFDIR, _LF
_real_read = bbdata.read


def _name_large(path, parts, tag, stamp):
    """The client's record of the large file in hand: its name, and one
    descriptor a chunk."""
    os.makedirs(_LF, exist_ok=True)
    with open(_LF + "/currentlargefile.xml", "w", encoding="utf-8") as fh:
        fh.write('<x bzfname="%s"/>' % path)
    for i in range(parts):
        f = _LF + "/onechunk_seq%05x.dat" % i
        with open(f, "w", encoding="utf-8") as fh:
            fh.write('<c chunkSeqNum="%x" startByteOffsetInOrigFile="%d" numBytesInMyChunk="%d" '
                     'sha1ofMyChunkInOrigFile="%s%d"/>' % (i, i * _PART, _PART, tag, i))
        os.utime(f, (stamp, stamp))


def _clear_large():
    shutil.rmtree(_LF, ignore_errors=True)


_clock = [NOON]
_log = []
_backup = {"total": 2 * 10 ** 12, "done": 10 ** 12, "pct": 50.0}


def _gather(slot=None, after=2, prev=None, size=4 * _PART, tx=0, field12=_PART, live=_PART):
    """One poll `after` seconds on. `slot` is (path, chunk hash) for the push a
    thread carries, `tx` the bytes sent since `prev`."""
    _clock[0] += after
    xml = ""
    if slot:
        line = "\t".join(["v"] * 8 + [slot[1], "0", "0", "0", str(field12), slot[0]]) + "\n"
        xml = ('<bzt numBytes_to_send_in_shm="%d" gmt_started="20260909120000" which_thread="3" '
               'hex_encoded_bz_done_line="%s"/>' % (live, line.encode().hex()))
    fakes = {"scan_procs": lambda: (1, ["bzt_003_bzt.xml"], False, True) if slot else (0, [], False, True),
             "read": lambda path: xml if path.endswith("_bzt.xml") else
                     (_real_read(path) if path.startswith(FIX) else ""),
             "tail_log": lambda n=800: "\n".join(_log) + "\n",
             "client_state": lambda: (None, None), "activity": lambda: None,
             "mem_info": lambda t: {}, "memory_by_process": lambda limit=5: [],
             "backup_totals": lambda *a, **k: dict(_backup), "_tx": lambda: 10 ** 9 + tx,
             "time": _PinnedClock(_clock[0])}
    fakes.update({n: (lambda *a, **k: None) for n in _AFTER_ETA})
    kept = {n: getattr(bbdata, n) for n in fakes}
    for n, v in fakes.items():
        setattr(bbdata, n, v)
    os.path.getsize = lambda path: size if "/dosdevices/" in path else _getsize(path)
    try:
        return bbdata.gather(prev)
    finally:
        os.path.getsize = _getsize
        for n, v in kept.items():
            setattr(bbdata, n, v)


def _fresh():
    bbdata._inflight = {}
    del bbdata._recent[:], bbdata._pending[:], _log[:]
    bbdata._completed_hist.clear()
    bbdata._upload_secs.clear()
    bbdata._chunk_seen.clear()
    bbdata._chunk_cache.update({"file": None, "map": {}, "total": 0})
    bbdata._rate_ema, bbdata._rate_polls = 0.0, 0


def _send(path, pushes, tag="s", size=4 * _PART):
    """Send a file's parts one after another. Returns the last poll's reading."""
    got = None
    for i in range(pushes):
        _gather((path, "%s%d" % (tag, i)), size=size)
        _log.append("%s - Leaving bztrans_thread_push - very successful first_attempt, "
                    "which_threadStr=03 elapsedSec=2, numBytes=%d bytes (10 MBytes), kBitsPerSec=10000"
                    % (time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(_clock[0] + 2)), _PART))
        got = _gather(size=size)
    return got


def _bundles():
    return [(r["done"], r["total"]) for r in bbdata._recent if r["chunked"]]


try:
    _clear_large()
    _fresh()
    _send("D:\\vm1\\disk.img", 5)                  # four parts and the push that follows them
    ok(_bundles() == [(4, 4)] and len(bbdata._completed_hist) == 1,
       "the push after a file's last part opens no second row: %r" % _bundles())
    _send("D:\\vm2\\disk.img", 5)
    ok(_bundles() == [(4, 4), (4, 4)] and len(bbdata._completed_hist) == 2,
       "a second file of the same name gets its own row and counts towards the ETA: %r" % _bundles())
    _send("D:\\vm2\\disk.img", 2)
    ok(_bundles() == [(4, 4), (4, 4)], "nor do parts sent again right after: %r" % _bundles())
    _gather(after=3600)
    _send("D:\\vm2\\disk.img", 5)
    ok(_bundles() == [(4, 4)] * 3 and len(bbdata._completed_hist) == 3,
       "the same file sent again an hour later is a new row: %r" % _bundles())

    # The chunk list was read once, when the file's name appeared. The client
    # writes it one descriptor at a time, so the count could stick at the first
    # few, and a second file of the same name was drawn with the first one's.
    _fresh()
    _clear_large()
    _name_large("D:\\vm1\\disk.img", 3, "a", 1000)
    _gather()
    _gather(("D:\\vm1\\disk.img", "a0"))
    _name_large("D:\\vm1\\disk.img", 6, "a", 1000)
    _got = _gather(("D:\\vm1\\disk.img", "a1"))["chunkmap"]
    ok(_got["total"] == 6 and _got["sent"] == [0] and _got["inflight"] == [1],
       "chunks listed after the first look are counted, and what was sent stands: %r" % _got)
    _send("D:\\vm1\\disk.img", 5, tag="a", size=6 * _PART)
    ok(_bundles() and _bundles()[-1][1] == 6, "and the row shows the full part count: %r" % _bundles())
    _name_large("D:\\vm1\\disk.img", 6, "b", 2000)
    _got = _gather(("D:\\vm1\\disk.img", "b0"))["chunkmap"]
    ok(_got is not None and _got["sent"] == [] and _got["inflight"] == [0],
       "the same file changed and sent again starts with no chunks sent: %r" % _got)
    _clear_large()
    _name_large("E:\\vm2\\disk.img", 5, "c", 2000)
    _got = _gather(("E:\\vm2\\disk.img", "c0"))["chunkmap"]
    ok(_got is not None and _got["total"] == 5 and _got["sent"] == [] and _got["file"] == "disk.img",
       "another file of the same name gets its own chunk list: %r" % _got)
    _clear_large()

    # The ETA went on for days from the last transfers after uploading stopped.
    _fresh()
    _eta = lambda got: got["backup"]["eta_seconds"]
    ok(_eta(_send("D:\\film.mkv", 5) and _gather()) is not None, "a finished transfer gives an ETA")
    ok(_eta(_gather(after=1800)) is not None, "half an hour of quiet does not take it away")
    ok(_eta(_gather(after=1900)) is None, "over an hour of it does")
    ok(_eta(_gather(after=3 * 86400)) is None, "and it stays away while nothing is sent")
    _send("D:\\next.mkv", 1)
    ok(_eta(_gather()) is not None, "the next part to land brings it back")
    # A long run of small files after large ones. No small push is seen as a
    # transfer, only in the log, and hours of them read as nothing being sent.
    _kept_log = list(_log)
    _prev, _before = None, bbdata._last_moved
    for _i in range(100):
        _log[:] = [time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(_clock[0] + 60))
                   + " - Leaving bztrans_thread_push - very successful"]
        _got = _gather(after=60, prev=_prev, tx=_i * 60 * _MB // 20)
        _prev = _got["_tx"]
    ok(bbdata._last_moved == _before and _eta(_got) is not None, "hours of small files keep an ETA, at the rate they go")
    _log[:] = _kept_log
    # A big file on a slow line can take hours between completions.
    _prev = None
    for _i in range(300):
        _got = _gather(after=60, prev=_prev, tx=_i * 60 * 4 * _MB)
        _prev = _got["_tx"]
    ok(_eta(_got) is not None, "bytes still going out keep it, with nothing finished for five hours")
    for _i in range(100):
        _got = _gather(after=60, prev=_prev, tx=299 * 60 * 4 * _MB + _i * 60 * 5000)
        _prev = _got["_tx"]
    ok(_eta(_got) is None, "a trickle of other traffic does not")

    # Before anything has finished the ETA comes from the live rate, whose average
    # started from nothing and put the first figure at over six times the truth.
    _fresh()
    _prev, _ratios = None, []
    for _i in range(12):
        _got = _gather(prev=_prev, tx=_i * 2 * 10 * _MB)
        _prev = _got["_tx"]
        _ratios.append(_eta(_got) and round(_eta(_got) / (10 ** 12 / (10 * _MB)), 2))
    ok(_ratios[1] is None and set(_ratios) == {None, 1.0},
       "the ETA waits for a few readings, then is right from the first: %r" % _ratios)

    # A slot whose byte count is still zero stopped the whole reading.
    _fresh()
    try:
        _got = _gather(("D:\\zero.bin", "z"), size=5 * _MB, field12=0, live=0)
        ok(_got["files"][0][0] == "zero.bin", "a slot with no part size yet is read like any other")
    except ZeroDivisionError as exc:
        ok(False, "a slot with no part size yet is read like any other: %r" % exc)
finally:
    bbdata.LFDIR = _lf_before
    _fresh()

# The trend compared the time left with yesterday's, so a backup exactly on
# schedule was a day better every day, and one that stood still was steady.
bbdata.ETA_HIST = os.path.join(FIX, "eta-hist")


class _PinnedDay(_PinnedClock):
    def strftime(self, fmt, t=None):
        return time.strftime(fmt, t or time.localtime(self._at))


def _trend(days_on, left_days):
    """The trend `days_on` days after noon, with that many days still to go."""
    bbdata.time = _PinnedDay(NOON + days_on * 86400)
    try:
        return bbdata._eta_trend({"eta_seconds": left_days * 86400.0, "eta_samples": 10})
    finally:
        bbdata.time = _saved["time"]


def _trend_from(*samples):
    if os.path.exists(bbdata.ETA_HIST):
        os.unlink(bbdata.ETA_HIST)
    return [_trend(*x) for x in samples][-1]


_t = _trend_from((0, 20), (1.4, 18.6))
ok(_t and _t["direction"] == "steady" and _t["delta_seconds"] == 0 and type(_t["delta_seconds"]) is int,
   "a backup on schedule is steady the next day: %r" % _t)
_t = _trend_from((0, 20), (6, 14))
ok(_t and _t["direction"] == "steady", "and after five days with no monitor running: %r" % _t)
_t = _trend_from((0, 20), (3, 20))
ok(_t and _t["direction"] == "worsening" and _t["delta_seconds"] == 3 * 86400,
   "one that has not moved in three days is three days slower: %r" % _t)
_t = _trend_from((0, 20), (1, 16))
ok(_t and _t["direction"] == "improving" and _t["delta_seconds"] == -3 * 86400,
   "one that gained three days is three days better: %r" % _t)
for _bad in ('{"20260908": 1728000.0}', '{"20260908": [1, null]}', '{"20260908": [1]}'):
    with open(bbdata.ETA_HIST, "w") as fh:
        fh.write(_bad)
    try:
        _t = _trend(0, 20)
    except Exception as exc:
        _t = exc
    ok(_t is None, "a day's record in another shape is passed over: %s %r" % (_bad, _t))

# The history files were emptied and then written, so a disk that filled up in
# between lost a year of them. The full disk is real as far as the code can
# tell: the file opens, and the write fails.
_hist = os.path.join(FIX, "full", "history")
os.makedirs(os.path.dirname(_hist))
_files_before = {n: getattr(bbdata, n) for n in
                 ("PROGRESS_HIST", "ETA_HIST", "MILESTONES_MARK", "DONE_MARK", "RPTS")}
bbdata.RPTS = os.path.join(FIX, "full-reports")
os.makedirs(bbdata.RPTS)
with open(bbdata.RPTS + "/bzstat_firstbackupfirstfileuploadedmillis.txt", "w") as fh:
    fh.write("1700000000000")
_real_open = open


class _FullDisk:
    def __init__(self, fh):
        self.fh = fh

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.fh.close()

    def write(self, text):
        raise OSError(28, "No space left on device")


def _full_open(path, mode="r", *a, **k):
    fh = _real_open(path, mode, *a, **k)
    return _FullDisk(fh) if "w" in mode else fh


_b = {"total": 4 * 1099511627776, "done": 4 * 1099511627776, "pct": 100.0, "eta_seconds": 86400.0, "eta_samples": 10}
for _const, _old, _call in (
        ("PROGRESS_HIST", '{"20200101": 1.5}', lambda: bbdata.progress_history(data=_b)),
        ("ETA_HIST", '{"20200101": [1577836800, 86400]}', lambda: bbdata._eta_trend(_b)),
        ("MILESTONES_MARK", '{"pct25": 1}', lambda: bbdata.milestones(_b)),
        ("DONE_MARK", "", lambda: bbdata.completion(_b))):
    setattr(bbdata, _const, _hist)
    with open(_hist, "w") as fh:
        fh.write(_old)
    bbdata.open = _full_open
    try:
        _call()
    finally:
        del bbdata.open
    ok(bbdata.read(_hist) == _old and os.listdir(os.path.dirname(_hist)) == ["history"],
       "%s survives a full disk, with nothing left beside it" % _const)
    _call()
    ok(len(bbdata.read(_hist)) > len(_old) and os.listdir(os.path.dirname(_hist)) == ["history"],
       "and is written once there is room")
for _n, _v in _files_before.items():
    setattr(bbdata, _n, _v)

# The banner sits beside a gauge drawn by human(), which renders TB at 1024^4.
# At a decimal 10^12 it announced the first terabyte over a gauge reading
# 931.3 GB, and the mark is latched to disk, so waiting could not correct it.
bbdata.MILESTONES_MARK = os.path.join(FIX, "milestones")
TIB = 1099511627776


def _tb1(done):
    try:
        os.unlink(bbdata.MILESTONES_MARK)
    except OSError:
        pass
    bbdata.milestones({"total": TIB * 4, "done": 1, "pct": 0.0})     # seen before it got there
    got = bbdata.milestones({"total": TIB * 4, "done": done, "pct": 10.0}) or []
    return "tb1" in [m["key"] for m in got]


ok(_tb1(TIB) is True, "the first-terabyte milestone fires at a tebibyte")
ok(_tb1(TIB - 1) is False, "and not one byte earlier")
ok(_tb1(10 ** 12) is False,
   "a decimal terabyte does not fire it, which is the gauge reading 931.3 GB")
ok(bbdata.human(TIB) == "1.0 TB", "human() agrees on where a terabyte starts")
ok(bbdata.milestones({"total": 0, "done": 0}) is None,
   "no totals means no judgement, as completion() also demands")

# A backup that was past these before the container first looked at it, an old
# one adopted by a new container for example, used to announce all of them as new.
bbdata.DONE_MARK = os.path.join(FIX, "first-backup-done")
_rpts_before, bbdata.RPTS = bbdata.RPTS, os.path.join(FIX, "first-backup-rpts")
os.makedirs(bbdata.RPTS)
with open(bbdata.RPTS + "/bzstat_firstbackupfirstfileuploadedmillis.txt", "w") as fh:
    fh.write("%d" % ((time.time() - 800 * 86400) * 1000))


def _at_done(pct, total=TIB * 5):
    done = int(total * pct / 100.0)
    b = {"total": total, "done": done, "pct": pct}
    return bbdata.completion(b), [m["key"] for m in bbdata.milestones(b) or []]


def _unmarked(content=None):
    for p in (bbdata.DONE_MARK, bbdata.MILESTONES_MARK):
        if os.path.exists(p):
            os.unlink(p)
        if content is not None:
            open(p, "w").write(content)


try:
    _unmarked()
    ok(_at_done(100.0) == (None, []), "a backup finished before it was first seen announces nothing")
    ok(_at_done(100.0) == (None, []), "nor on the next poll")
    ok(_at_done(60.0) == (None, []) and _at_done(100.0) == (None, []), "nor when new files take it back over the line")
    _unmarked("")
    ok(_at_done(100.0)[1] == [], "an emptied milestone record does not replay them")
    _unmarked()
    ok(_at_done(30.0, TIB * 3) == (None, []), "a first look part way announces nothing already passed")
    ok(_at_done(55.0, TIB * 3) == (None, ["pct50", "tb1"]), "and what is passed after that is announced")
    _c, _m = _at_done(99.0, TIB * 3)
    ok(_c is not None and _c["days"] == 800 and "pct75" in _m, "the finish is announced once it has been seen coming")
    ok(_at_done(99.0, TIB * 3)[0] == _c, "and stays up while it is fresh")
    _unmarked()
    ok(_at_done(0.0) == (None, []) and _at_done(100.0) == (None, []),
       "a total with nothing done yet, as a client still counting gives, is not a look at the backup")
    _unmarked()
    open(bbdata.MILESTONES_MARK, "w").write('{"pct25": 1700000000}')
    ok(_at_done(55.0)[1] == ["pct50", "tb1"], "a record from an earlier build counts as having looked")
finally:
    bbdata.RPTS = _rpts_before

# One physical rate, two branches: the measured one divides bytes by seconds, the
# fallback is handed the client's kbit figure. Dividing by 8192 rather than
# 8388.608 mixed 1000-bit kbits with 1024-based mebibytes and read 2.4% high.
MEASURED = bbdata.rate_str(10 * 1048576, 1)
FALLBACK = bbdata.rate_str(0, 0, 10 * 1048576 * 8 / 1000.0)
ok(MEASURED == "10.00 MB/s", "the measured branch reads 10 MiB/s as 10.00 MB/s")
ok(FALLBACK == MEASURED, "the fallback branch agrees with it exactly (%s)" % FALLBACK)
ok(bbdata.rate_str(0, 0, 0) == "", "no rate and no fallback prints nothing")
ok(bbdata.rate_str(1024, 1) == "8 kbit/s", "a slow rate stays in kbit/s")

# A bundle that spans midnight has a negative span until the day is added back.
r = {"small": False, "chunked": True, "done": 3, "total": 4,
     "bytes": 10 * 1048576, "first": 86390, "last": 10}
ok(bbdata.rec_cols(r) == ("3/4", "10 MB", "0.50 MB/s"),
   "a bundle spanning midnight is rated over 20 seconds, not a negative span")
r_over = dict(r, done=9, total=4)
ok(bbdata.rec_cols(r_over)[0] == "4/4",
   "a bundle whose total went wrong once is clamped rather than counting past it")
ok(bbdata.rec_cols({"small": True, "dedup": True})[1] == "already backed up",
   "a deduplicated small file says so in the web page's own words")
ok(bbdata.rec_cols({"small": True, "dedup": True}, wide=False)[1] == "dedup",
   "and in nine characters for the terminal")


# ---- quiet hours ----------------------------------------------------------------------
import bbquiet

bbquiet.CONF = os.path.join(FIX, "bb-api", "quiet.json")
DAILY = {"days": [0, 1, 2, 3, 4, 5, 6], "start": "22:00", "end": "07:00"}
CONF = {"enabled": True, "windows": [DAILY]}


def _local(y, mo, d, h, mi):
    """Local epoch for a wall clock, with the C library picking the offset. The
    boundaries under test are built the same way, so a test that agreed with the
    code by accident would have to agree with the platform's zone data too."""
    return time.mktime((y, mo, d, h, mi, 0, 0, 0, -1))


def _wall(epoch):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(epoch))


# The two days a year the local day is 23 or 25 hours long are exactly the days
# an end built by adding seconds to a start lands an hour off the wall clock the
# user typed. Europe/London because the container's TZ is the user's, and this
# fork's are in the UK.
_tz_before = os.environ.get("TZ")
os.environ["TZ"] = "Europe/London"
time.tzset()
try:
    w, start, end = bbquiet.in_window(CONF, _local(2026, 3, 29, 5, 0))
    ok(w is not None, "05:00 on the spring-forward Sunday is inside a 22:00-07:00 window")
    ok(_wall(start) == "2026-03-28 22:00", "the window started at the 22:00 the user typed")
    ok(_wall(end) == "2026-03-29 07:00",
       "and ends at the 07:00 they typed, not 08:00, across the hour that vanished")
    w, _, nxt = bbquiet.in_window(CONF, _local(2026, 3, 29, 12, 0))
    ok(w is None and _wall(nxt) == "2026-03-29 22:00",
       "the next start that evening is 22:00 local")
    w, _, nxt = bbquiet.in_window(CONF, _local(2026, 10, 25, 12, 0))
    ok(w is None and _wall(nxt) == "2026-10-25 22:00",
       "and 22:00 local on the autumn-back Sunday, across the hour that happened twice")
    w, start, end = bbquiet.in_window(CONF, _local(2026, 10, 25, 5, 0))
    ok(w is not None and _wall(end) == "2026-10-25 07:00",
       "a window running through the repeated hour still ends at 07:00")
    # 01:30 does not exist on 29 March and resolves to 02:30, which was also the
    # end, so the window was never entered.
    GAP = {"windows": [dict(DAILY, start="01:30", end="02:30")]}
    w, start, end = bbquiet.in_window(GAP, _local(2026, 3, 29, 3, 0))
    ok(w is not None and end - start == 3600, "a window starting in the skipped hour still runs, for its usual hour")
    ok(bbquiet.in_window(GAP, _local(2026, 3, 29, 4, 0))[0] is None, "and ends")
    w, start, end = bbquiet.in_window(GAP, _local(2026, 3, 30, 2, 0))
    ok(w is not None and _wall(end) == "2026-03-30 02:30", "and keeps to the clock the night after")
finally:
    if _tz_before is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = _tz_before
    time.tzset()

# A weekday-limited window must not be found on a day it does not list.
MON = {"days": [0], "start": "01:00", "end": "02:00"}
w, _, nxt = bbquiet.in_window({"windows": [MON]}, _local(2026, 6, 10, 1, 30))  # a Wednesday
ok(w is None, "a Monday-only window is not open on a Wednesday")
ok(_wall(nxt) == "2026-06-15 01:00", "and the next start is the following Monday")

sch = bbquiet.Scheduler(lambda name: (True, "ok"), log=lambda m: None)
st = sch.state({"enabled": True, "windows": [DAILY]}, _local(2026, 6, 10, 12, 0))
ok(st["in_window"] is False, "state() says it is outside a window at noon")
ok(st["window_end"] is None,
   "window_end is null outside a window, rather than the next start wearing that name")
ok(st["next_start"] == int(_local(2026, 6, 10, 22, 0)), "next_start carries it instead")
st = sch.state({"enabled": True, "windows": [DAILY]}, _local(2026, 6, 10, 23, 0))
ok(st["in_window"] is True and st["next_start"] is None,
   "inside a window it is the other way round")
ok(st["window_end"] == int(_local(2026, 6, 11, 7, 0)), "and window_end is the window's end")


def _scheduler():
    """A scheduler with the action recorded rather than run. The action itself
    goes to a separate thread, so the test waits on it: the poll loop must not
    block on a cold Wine start, which is why it is threaded at all."""
    seen = []
    rang = threading.Event()

    def runner(name):
        seen.append(name)
        rang.set()
        return True, "ok"

    return bbquiet.Scheduler(runner, log=lambda m: None), seen, rang


API_RUNNING = {"ok": True, "paused": False}
IN = _local(2026, 6, 10, 22, 5)          # a Wednesday, inside 22:00-07:00
OUT = _local(2026, 6, 11, 8, 0)          # the next morning, outside it

sch, seen, rang = _scheduler()
ok(sch.observe(API_RUNNING, CONF, _local(2026, 6, 10, 21, 0)) is None,
   "an hour before the window nothing happens")
ok(sch.observe(API_RUNNING, CONF, IN) == "paused-now", "entering the window pauses")
ok(rang.wait(5) and seen == ["pause"], "and the action it ran was the pause verb")
ok(sch.last["action"] == "pause" and sch.active,
   "the record for the page is filled in before the action finishes")

sch, seen, rang = _scheduler()
sch.observe(API_RUNNING, CONF, IN)
ok(rang.wait(5), "the pause ran")
rang.clear()
sch.observe(API_RUNNING, CONF, OUT)
ok(rang.wait(5) and seen == ["pause", "backup-now"], "leaving the window resumes")
ok(not sch.active, "and the scheduler stops holding the pause")

# The client's pause expires after about two hours and it resumes itself.
# Inside a window that is re-paused. A person resuming by hand is told apart by
# the deadline the client recorded: before it, a person resumed it,
# and the scheduler holds off until the window ends.
sch, seen, rang = _scheduler()
sch.observe(API_RUNNING, CONF, IN)
ok(rang.wait(5) and seen == ["pause"], "the window pauses the backup")
until = int(IN + 7200)
paused = {"ok": True, "paused": True, "pause": {"until": until}}
ok(sch.observe(paused, CONF, IN + 120) == "paused", "while it holds, nothing more is done")
ok(sch.paused_until == until, "the client's deadline is remembered")
ok(sch.observe(API_RUNNING, CONF, IN + 300) == "override",
   "a resume well before that deadline reads as a person, not the deadline passing")
ok(sch.override_until == _local(2026, 6, 11, 7, 0), "the override runs to the window's end")
ok(sch.observe(API_RUNNING, CONF, IN + 400) == "override",
   "and a later poll inside the window does not pause again")
ok(seen == ["pause"], "so the pause verb was issued once, not twice")
ok(sch.observe(API_RUNNING, CONF, _local(2026, 6, 11, 7, 30)) is None,
   "the override lapses with the window")

# Past the deadline the client resumed itself, which is the case that is re-paused.
sch, seen, rang = _scheduler()
sch.observe(API_RUNNING, CONF, IN)
rang.wait(5)
sch.observe({"ok": True, "paused": True, "pause": {"until": int(IN + 120)}}, CONF, IN + 60)
rang.clear()
ok(sch.observe(API_RUNNING, CONF, IN + 300) == "repaused",
   "a resume after the client's own deadline is the client, so the pause is re-issued")
ok(rang.wait(5) and seen == ["pause", "pause"], "and the pause verb runs a second time")

sch, seen, rang = _scheduler()
sch.observe(API_RUNNING, CONF, IN)
rang.wait(5)
rang.clear()
ok(sch.observe(API_RUNNING, {"enabled": False, "windows": [DAILY]}, IN + 200) is None,
   "turning quiet hours off inside a window resumes")
ok(rang.wait(5) and seen == ["pause", "backup-now"], "with the backup-now verb")
ok(sch.observe({"ok": False}, CONF, IN) is None, "a payload that is not ok is not acted on")
ok(sch.observe(None, CONF, IN) is None, "nor is no payload at all")

# ---- quiet hours over a restart ----
# A restart is a new scheduler on the same file. The window ends at 23:00 here,
# over an hour before the client's deadline, so a pause nobody ends is still in
# force after it. Actions are noted as they are handed over, so there is no
# thread to wait for, and the runner fails so that nothing rests on its answer.
bbquiet.STATE = os.path.join(FIX, "bb-api", "quiet-state.json")
SHORT = {"enabled": True, "windows": [dict(DAILY, end="23:00")]}
OFF = dict(SHORT, enabled=False)
EVENING = _local(2026, 6, 10, 21, 0)
END = _local(2026, 6, 10, 23, 0)
UNTIL = int(IN + 7200)


def _paused(until=UNTIL, who="here"):
    return {"ok": True, "paused": True, "pause": {"until": until}, "pause_label": {"who": who}}


def _start(afresh=False):
    if afresh and os.path.exists(bbquiet.STATE):
        os.unlink(bbquiet.STATE)
    sch = bbquiet.Scheduler(lambda name: (False, "no"), log=lambda m: None, store=bbquiet.STATE)
    sent, act = [], sch._act
    sch._act = lambda name, why, now: (sent.append(name), act(name, why, now))
    return sch, sent


OURS = [(IN, API_RUNNING), (IN + 60, _paused())]         # quiet hours paused, and saw the deadline
LATER = _paused(UNTIL + 900)                             # a pause somebody set after that one
CLIENTS = _paused(UNTIL + 900, who="client")             # and one the client set, offline for example
for before, after, want, what in (
        (OURS, [(IN + 600, _paused()), (END, _paused()), (END + 2, API_RUNNING)],
         ["backup-now"], "our pause is ended with the window"),
        (OURS, [(END + 600, _paused()), (END + 602, API_RUNNING)],
         ["backup-now"], "also when the window ended while the container was down"),
        (OURS[:1], [(IN + 60, _paused()), (END, _paused())],
         ["backup-now"], "also when the container stopped before the deadline was seen"),
        (OURS + [(END, _paused())], [(END + 60, _paused())],
         ["backup-now"], "a resume that had not worked is sent again"),
        ([(IN, _paused())], [(IN + 600, _paused()), (END, _paused())],
         [], "a pause that was never ours is left alone"),
        (OURS, [(IN + 600, LATER), (END, LATER)],
         [], "so is one that has replaced ours"),
        (OURS[:1], [(IN + 60, CLIENTS), (END, CLIENTS)],
         [], "so is one the client chose"),
        (OURS, [(IN + 600, API_RUNNING)],
         ["pause"], "a pause that has gone is set again while the window is open"),
        (OURS, [(END + 600, API_RUNNING)],
         [], "and needs nothing once the window is over"),
        (OURS, [(IN + 600, _paused()), (IN + 620, API_RUNNING)],
         ["pause"], "one that goes while the client is starting is set again too"),
        (OURS, [(IN + 600, _paused()), (IN + 600 + bbquiet.START_UP, API_RUNNING), (END - 1, API_RUNNING)],
         [], "one that goes later was ended by a person, as without a restart"),
        (OURS + [(IN + 300, API_RUNNING)], [(IN + 600, API_RUNNING), (END - 1, API_RUNNING), (END, API_RUNNING)],
         [], "a backup started by hand stays running until the window ends"),
        (OURS + [(IN + 300, API_RUNNING)], [(IN + 600, API_RUNNING), (IN + 86400, API_RUNNING)],
         ["pause"], "and is paused by the next window")):
    for _n, _polls in enumerate((before, after)):
        sch, sent = _start(afresh=not _n)
        for _t, _payload in _polls:
            sch.observe(_payload, SHORT, _t)
    ok(sent == want, "over a restart: %s: %s" % (what, sent or "nothing sent"))

# A resume can fail, and one that bzcli says worked can leave the pause in force.
# It used to be sent once and forgotten.
RETRY = bbquiet.RETRY
for steps, want, what in (
        ([(END, _paused(), SHORT), (END + 2, _paused(), SHORT), (END + RETRY - 1, _paused(), SHORT)],
         ["backup-now"], "a resume is not sent again at every poll"),
        ([(END, _paused(), SHORT), (END + RETRY, _paused(), SHORT), (END + 2 * RETRY, _paused(), SHORT)],
         ["backup-now"] * 3, "it is sent again every few minutes while the pause is in force"),
        ([(END, _paused(), SHORT), (END + 2, API_RUNNING, SHORT), (END + RETRY, _paused(), SHORT)],
         ["backup-now"], "and never once the pause has gone"),
        ([(END, _paused(), SHORT), (END + RETRY, LATER, SHORT), (END + 2 * RETRY, LATER, SHORT)],
         ["backup-now"], "nor for a pause that somebody has set since"),
        ([(IN + 100, _paused(), OFF), (IN + 100 + RETRY, _paused(), OFF)],
         ["backup-now"] * 2, "the same goes for quiet hours being turned off"),
        ([(IN + 100, _paused(), OFF), (IN + 102, _paused(), SHORT), (IN + 104, API_RUNNING, SHORT),
          (IN + 200, API_RUNNING, SHORT)],
         ["backup-now", "pause"], "turned off and on again, our own resume is not taken for a person's"),
        ([(UNTIL + 2, API_RUNNING, CONF), (UNTIL + 4, API_RUNNING, SHORT)],
         ["pause"], "a window that ends as a pause is being set waits for it"),
        ([(UNTIL + 2, API_RUNNING, CONF), (UNTIL + 4, API_RUNNING, SHORT), (UNTIL + 9, LATER, SHORT)],
         ["pause", "backup-now"], "and then ends it"),
        ([(IN + 600, CLIENTS, SHORT), (END, CLIENTS, SHORT), (END + RETRY, CLIENTS, SHORT)],
         [], "a pause the client has set over ours is left to the client"),
        ([(IN + 600, CLIENTS, SHORT), (IN + 900, API_RUNNING, SHORT)],
         ["pause"], "and when the client ends it inside the window, that is not taken for a person")):
    sch, sent = _start(afresh=True)
    for _t, _payload in OURS:
        sch.observe(_payload, SHORT, _t)
    for _t, _payload, _conf in steps:
        sch.observe(_payload, _conf, _t)
    ok(sent[1:] == want, "%s: %s" % (what, sent[1:]))

# The file itself.
ok(bbweb._quiet.store == bbquiet.STATE, "the service keeps its scheduler's state on disk")
sch, sent = _start(afresh=True)
_writes, _write = [], bbquiet._write
bbquiet._write = lambda path, rec: (_writes.append(dict(rec)), _write(path, rec))
try:
    sch.observe({"ok": True, "paused": False}, OFF, IN)
    ok(_writes == [], "nothing is written where quiet hours is not in use")
    sch.observe(API_RUNNING, SHORT, IN)
    ok([w["active"] for w in _writes] == [True], "a pause is on record")
    for _t in range(60, 600, 2):
        sch.observe(_paused(), SHORT, IN + _t)
    ok(_writes[1:] == [{"active": True, "paused_until": UNTIL, "override_until": None}],
       "then its deadline, and polls that change nothing write nothing")
finally:
    bbquiet._write = _write
ok(os.stat(bbquiet.STATE).st_mode & 0o777 == 0o600, "the file is private, like the others beside it")
_seen = []


def _look(name):
    with open(bbquiet.STATE, encoding="utf-8") as fh:
        _seen.append(json.load(fh)["active"])
    return True, "ok"


class _Now:
    """A thread that runs where it is started, so that the order is fixed."""
    def __init__(self, target, args, daemon):
        self.start = lambda: target(*args)


os.unlink(bbquiet.STATE)
_thread, threading.Thread = threading.Thread, _Now
try:
    bbquiet.Scheduler(_look, log=lambda m: None, store=bbquiet.STATE).observe(API_RUNNING, SHORT, IN)
finally:
    threading.Thread = _thread
ok(_seen == [True], "it is written before bzcli is asked, so a restart then still knows the pause")
for _bad in ("", "[]", "{", '{"active": "yes", "paused_until": "soon", "override_until": [1]}'):
    with open(bbquiet.STATE, "w", encoding="utf-8") as fh:
        fh.write(_bad)
    sch, sent = _start()
    ok(sch.observe(API_RUNNING, SHORT, IN) == "paused-now", "a file that makes no sense reads as nothing held: %r" % _bad)
# A path whose parent is a file cannot be written by anyone, root included.
_lines = []
sch = bbquiet.Scheduler(lambda name: (True, "ok"), log=_lines.append, store=bbapi.KEYS + "/quiet-state.json")
sch._run = lambda *a: None
ok(sch.observe(API_RUNNING, SHORT, IN) == "paused-now" and sch.observe(_paused(), SHORT, IN + 60) == "paused",
   "a file that cannot be written does not stop the pause")
sch.save_at -= bbquiet.SAVE_AGAIN
sch.observe(_paused(), SHORT, IN + 120)
ok(len(_lines) == 1 and "cannot be saved" in _lines[0], "and is reported once: %s" % _lines)
# One that fails is tried again, but not at every poll.
sch, sent = _start(afresh=True)
_tries = []


def _full(path, rec):
    _tries.append(rec)
    raise OSError("no space")


bbquiet._write = _full
try:
    sch.skip(SHORT, EVENING)
    for _t in range(0, 40, 2):
        sch.observe(API_RUNNING, SHORT, EVENING + _t)
    ok(len(_tries) == 1, "a state file that cannot be written is not tried at every poll: %d" % len(_tries))
    sch.undo(); sch.skip(SHORT, EVENING)
    sch.pause_until(EVENING + 60, SHORT, EVENING)
    ok(len(_tries) == 2 and "one_off" in _tries[1], "a change is tried at once")
    sch.undo("pause"); sch.skip(SHORT, EVENING)
finally:
    bbquiet._write = _write
ok(not os.path.exists(bbquiet.STATE), "nothing has been saved so far")
sch.save_at -= bbquiet.SAVE_AGAIN
sch.observe(API_RUNNING, SHORT, EVENING + 100)
ok(_start()[0].skips == sch.skips != [], "a skip that could not be saved is saved later, so that a restart keeps it")
os.unlink(bbquiet.STATE)

# ---- unsaved edits on the Settings page -----------------------------------------------
# Quiet hours and the recovery switch are read again every 30 seconds. The page's
# own script runs here against elements that only hold what is put in them, and
# the poll is fired by hand.
_EDITS_JS = r"""
var fs = require('fs'), els = {}, polls = [], out = {};
function el(id){
  return els[id] || (els[id] = {id: id, innerHTML: '', textContent: '', value: '', checked: false, hidden: false,
    style: {}, dataset: {}, children: [], files: [], on: {}, classList: {contains: function(){ return false; }},
    addEventListener: function(ev, f){ (this.on[ev] = this.on[ev] || []).push(f); },
    fire: function(ev, target){ var t = this; (this.on[ev] || []).forEach(function(f){ f({target: target || t}); }); },
    querySelector: function(){ return null; }, querySelectorAll: function(){ return []; },
    insertAdjacentHTML: function(where, html){ this.innerHTML += html; },
    setAttribute: function(){}, getAttribute: function(){ return null; }});
}
var stored = {
  'manage/quiet': {config: {enabled: false, windows: []}, state: {enabled: false, in_window: false}},
  'manage/watchdog': {enabled: false, source: 'variable', variable: false, running: false}};
var refuse = false;
global.document = {getElementById: el, querySelector: function(){ return null; }, querySelectorAll: function(){ return []; },
  addEventListener: function(){}, createElement: function(){ return el('made'); }, documentElement: el('root'), body: el('body')};
global.window = global; global.parent = global;
global.location = {origin: 'http://x', search: ''};
global.localStorage = {getItem: function(){ return null; }};
global.fetch = function(url, opt){
  var post = opt && opt.method === 'POST';
  if(post && !refuse && url === 'manage/quiet') stored[url].config = JSON.parse(opt.body);
  if(post && !refuse && url === 'manage/watchdog') stored[url].enabled = JSON.parse(opt.body).enabled === true;
  var text = JSON.stringify(post && refuse ? {error: 'no'} : stored[url] || {});
  return Promise.resolve({ok: !(post && refuse), json: function(){ return Promise.resolve(JSON.parse(text)); },
                          text: function(){ return Promise.resolve(text); }});
};
var wait = global.setTimeout;
global.setTimeout = function(){ return 0; };
global.setInterval = function(f){ polls.push(f); };
process.on('unhandledRejection', function(){});       // sections this has no answer for
function settle(){ return new Promise(function(done){ wait(done, 20); }); }
function poll(){ polls.forEach(function(f){ f(); }); return settle(); }
function rows(){ return el('windows').innerHTML.split('class="win"').length - 1; }
function look(name){ out[name] = [rows(), el('quiet-enabled').checked, el('wd-enabled').checked]; }
(0, eval)(fs.readFileSync(0, 'utf8'));
settle().then(function(){
  el('win-add').fire('click');
  return poll();
}).then(function(){
  look('added');
  stored['manage/quiet'].state = {enabled: true, in_window: true, window_end: 1800000000, active: true};
  stored['manage/watchdog'].running = true;
  el('quiet-enabled').checked = true; el('quiet-enabled').fire('change');
  el('wd-enabled').checked = true; el('wd-enabled').fire('change');
  return poll();
}).then(function(){
  look('edited');
  out.state = [el('quiet-state').textContent, el('wd-state').textContent];
  refuse = true; el('quiet-save').fire('click'); el('wd-save').fire('click');
  return settle().then(poll);
}).then(function(){
  look('refused');
  refuse = false; el('quiet-save').fire('click'); el('wd-save').fire('click');
  return settle();
}).then(function(){
  stored['manage/quiet'].config = {enabled: false, windows: [{days: [1], start: '01:00', end: '02:00'}, {days: [2], start: '01:00', end: '02:00'}]};
  stored['manage/watchdog'].enabled = false;
  return poll();
}).then(function(){
  look('elsewhere');
  el('windows').innerHTML += '<!-- time box open -->';
  return poll();
}).then(function(){
  out.redrawn = el('windows').innerHTML.indexOf('time box open') < 0;
  el('windows').fire('click', {classList: {contains: function(c){ return c === 'win-remove'; }},
                               closest: function(){ return {remove: function(){}}; }});
  return poll();
}).then(function(){ look('removed'); console.log(JSON.stringify(out)); });
"""
if shutil.which("node"):
    _run = subprocess.run(["node", "-e", _EDITS_JS], capture_output=True, text=True, timeout=60,
                          input="\n".join(re.findall(r"<script>(.*?)</script>", bbweb.SETTINGS_HTML, re.S)))
    _got = json.loads(_run.stdout) if _run.returncode == 0 and _run.stdout else {}
    if not _got:
        print(_run.stderr[-2000:])
    ok(_got.get("added") == [1, False, False], "a window added and not saved outlives the poll: %r" % _got.get("added"))
    ok(_got.get("edited") == [1, True, True], "so do both switches: %r" % _got.get("edited"))
    ok("Paused by quiet hours" in str(_got.get("state")) and "watchdog running" in str(_got.get("state")),
       "while the state beside them still follows the container: %r" % _got.get("state"))
    ok(_got.get("refused") == [1, True, True], "a save that is refused keeps the edits: %r" % _got.get("refused"))
    ok(_got.get("elsewhere") == [2, False, False],
       "with nothing unsaved, a change made elsewhere is shown: %r" % _got.get("elsewhere"))
    ok(_got.get("redrawn") is False, "and an answer that has not changed redraws nothing")
    ok(_got.get("removed") == [0, False, False], "a window removed and not saved stays removed: %r" % _got.get("removed"))
else:
    print("SKIP unsaved edits on the Settings page: no node here")

# Warnings and Notifications share one table, a column each. Reading one of them
# again must leave unsaved boxes in the other's column, and the page's own script
# runs here to show it.
_KINDS_JS = _EDITS_JS[:_EDITS_JS.index("(0, eval)(")] + r"""
// Drawing the table makes its boxes afresh, even from the same text.
var boxes = [], drawn = '';
Object.defineProperty(el('kinds'), 'innerHTML', {get: function(){ return drawn; }, set: function(html){
  drawn = html;
  boxes = (html.match(/<input[^>]*>/g) || []).map(function(t){
    return {cls: (/class="([^"]*)"/.exec(t) || [])[1], value: (/value="([^"]*)"/.exec(t) || [])[1], checked: / checked/.test(t)}; });
}});
document.querySelectorAll = function(sel){ return boxes.filter(function(b){ return '.' + b.cls === sel; }); };
function box(cls, value){ return document.querySelectorAll(cls).filter(function(b){ return b.value === value; })[0]; }
function see(name){ out[name] = [box('.show-key', 'stale').checked, box('.ev-key', 'stale').checked, el('skipped-threshold').value]; }
function store(hidden, event, from){
  stored['manage/notices'] = {hidden: hidden, dismissed: [], kinds: [{key: 'stale', label: 'l', does: 'd', event: 'stale'}]};
  stored['manage/notify'] = {endpoints: [], events: {stale: event}, event_list: [], skipped_threshold: from};
}
function edit(show, notify, from){
  box('.show-key', 'stale').checked = show; box('.ev-key', 'stale').checked = notify; el('skipped-threshold').value = from;
}
// Each starts from a page that shows the store, as a visit does.
function fresh(){ store([], true, 1); xferReload(['notifications', 'warnings']); return settle(); }
store([], true, 1);
(0, eval)(fs.readFileSync(0, 'utf8'));
settle().then(function(){
  see('first');
  // The other reading first, on a page with no table yet.
  NOTICES = NOTIFY = null; NOTICES_JSON = ''; el('kinds').innerHTML = '';
  return loadNotices().then(loadNotify);
}).then(function(){
  see('firstOther'); edit(true, false, 9);
  store(['stale'], true, 1); xferReload(['warnings']);
  return settle();
}).then(function(){ see('warnings'); return fresh(); }).then(function(){
  edit(false, true, 9); store([], false, 4); xferReload(['notifications']);
  return settle();
}).then(function(){ see('notifications'); return fresh(); }).then(function(){
  edit(true, true, 9); store(['stale'], false, 4); xferReload(['notifications', 'warnings']);
  return settle();
}).then(function(){ see('both'); return fresh(); }).then(function(){
  // The file held what was stored already, so the answer is the last one again.
  edit(false, false, 9); xferReload(['warnings', 'notifications']);
  return settle();
}).then(function(){
  see('unchanged');
  // The poll can see the new warnings while a long import is still running.
  edit(true, false, 9); store(['stale'], true, 1);
  return poll();
}).then(function(){ see('polled'); console.log(JSON.stringify(out)); });
"""
if shutil.which("node"):
    _run = subprocess.run(["node", "-e", _KINDS_JS], capture_output=True, text=True, timeout=60,
                          input="\n".join(re.findall(r"<script>(.*?)</script>", bbweb.SETTINGS_HTML, re.S)))
    _got = json.loads(_run.stdout) if _run.returncode == 0 and _run.stdout else {}
    if not _got:
        print(_run.stderr[-2000:])
    # Each is [Show, Notify, the skipped files threshold].
    for _name, _want, _what in (
            ("first", [True, True, 1], "the table is first drawn from what is stored"),
            ("firstOther", [True, True, 1], "whichever of the two answers comes first"),
            ("warnings", [False, False, 9], "importing Warnings alone leaves unsaved notification settings"),
            ("notifications", [False, False, 4], "importing Notifications alone leaves unsaved Show boxes"),
            ("both", [False, False, 4], "importing both draws both as stored"),
            ("unchanged", [True, True, 1], "even when the file held what was stored already"),
            ("polled", [False, False, 9], "a poll that sees new warnings leaves unsaved notification settings")):
        ok(_got.get(_name) == _want, "%s: %r" % (_what, _got.get(_name)))
else:
    print("SKIP the warnings and events table: no node here")


# ---- passes that lose the four-hour lock ---------------------------------------------
# Client 10.0.3.1075 loses its four-hour lock under Wine on every pass while large
# files keep uploading, so nothing else the monitor reads looks wrong. The log's
# error line is the signal, and one loss is not enough: a restart mid-pass
# leaves one behind.
ok(bbdata.lost_lock("x\nLost four hour lock\ny\n") == 0, "one loss is not a warning")
ok(bbdata.lost_lock("Lost four hour lock\n" * 3) == 3, "three losses are")
# Once a pass records its bz_done file it has cleared the step every loss
# happens at, so losses before that line are history and the warning clears
# the same day rather than at the next log rotation (a user's report: bb-doctor
# still failed a working install hours after the fix).
_recovered = "Lost four hour lock\n" * 6 + "ToDoUtils.cpp:1379 bz_done file recorded for upload: x\n" + "chunk lines\n"
ok(bbdata.lost_lock(_recovered) == 0, "losses before a pass that got past that point no longer warn")
ok(bbdata.lost_lock(_recovered + "Lost four hour lock\n" * 2) == 2,
   "losses after it count from that point, not from the start of the log")
_tail = bbdata.tail_log
bbdata.tail_log = lambda n=800: "ERROR:\tLost four hour lock\n" * 2
try:
    kinds = [k for k, _ in bbdata.health()]
finally:
    bbdata.tail_log = _tail
ok("lostlock" in kinds, "health() raises lostlock from the transmit log: %r" % kinds)

# Each day has its own log. The count started again at midnight, so the warning
# went away until the new log held two losses of its own.
_ld_before, bbdata.LOGDIR = bbdata.LOGDIR, os.path.join(FIX, "bztransmit")
os.makedirs(bbdata.LOGDIR)


def _tlog(day, text, stamp):
    p = os.path.join(bbdata.LOGDIR, "bztransmit%d.log" % day)
    with open(p, "w") as fh:
        fh.write(text)
    os.utime(p, (stamp, stamp))


_LOST = "ERROR:\tLost four hour lock\n"
_PASS = "ToDoUtils.cpp:1379 bz_done file recorded for upload: x\n"
try:
    _tlog(23, _LOST * 9, 1000)
    _tlog(24, _PASS + _LOST * 4, 2000)
    ok(bbdata.lost_lock() == 4, "yesterday's losses count")
    _tlog(25, "started\n" + _LOST, 3000)
    ok(bbdata.lost_lock() == 5, "and still do once a new day's log begins: %r" % bbdata.lost_lock())
    _tlog(25, _LOST + _PASS, 3000)
    ok(bbdata.lost_lock() == 0, "a pass in the new log clears them")
    _tlog(25, _PASS + "chunk line\n" * 30000, 3000)
    ok(bbdata.lost_lock() == 0, "also when a busy day has pushed that pass out of the log's tail")
finally:
    bbdata.LOGDIR = _ld_before

# Drives by letter, not by size, and a letter that has carried two volumes (a
# remap gives the drive a new identity) shows the newer first, the older marked.
def _vol(g, hexmp, seen):
    return '<bzvolume bzVolumeGuid="%s" mountPointPathHex="%s" lastTimeVolumeWasSeenAttachedGmtMillis="%d" />' % (g, hexmp, seen)
_files = {
    bbdata.BZSTAT_TOTAL: "".join('<bzvolume bzVolumeGuid="%s" pervol_sel_for_backup_numbytes="%d" pervol_sel_for_backup_numfiles="10" />' % (g, n)
                                 for g, n in (("vH", 900), ("vD", 500), ("vYold", 10), ("vE", 700), ("vYnew", 300))),
    bbdata.BZSTAT_REMAIN: "",
    bbdata.BZ + "/bzvolumes.xml": "".join((_vol("vH", "483a5c", 5), _vol("vD", "443a5c", 5), _vol("vYold", "593a5c", 1),
                                          _vol("vE", "453a5c", 5), _vol("vYnew", "593a5c", 9))),
}
_rd = bbdata.read
bbdata.read = lambda path: _files.get(path, "")
try:
    _pv = bbdata.per_volume()
finally:
    bbdata.read = _rd
ok([(v["path"], v["detached"]) for v in _pv] == [("D:\\", False), ("E:\\", False), ("H:\\", False), ("Y:\\", False), ("Y:\\", True)],
   "drives come in letter order, the older volume on a reused letter last and marked: %r" % [(v["path"], v["detached"]) for v in _pv])
ok(_pv[3]["total"] == 300, "and the current Y: is the one seen attached most recently")

# The scanner's log names the directories it could not open. A disk's file
# list ends at the first, so the Monitor warns while one still exists under
# that name, and stops once it has been renamed (the test host, 2026-10-07).
_scanlog = ('2026-10-07 13:15:29.584       1820 - WARNING: GetListOfFileInfosInDir (processId=1820) FindFirstFile_C failed, '
            'dirPat=D:\\Senary\\Beating The "Butt" On Your Own\\*, GetLastError=123\n'
            'x - FindFirstFile_C failed, dirPat=G:\\Music\\Father of All...\\*, GetLastError=3, and_a_lastError_of_3_means ERROR_PATH_NOT_FOUND\n'
            'x - FindFirstFile_C failed, dirPat=G:\\Music\\Father of All...\\*, GetLastError=3\n')
ok(bbdata.scan_stops(_scanlog, exists=lambda w: True) == [('D:\\Senary\\Beating The "Butt" On Your Own', "123"),
                                                         ("G:\\Music\\Father of All...", "3")],
   "scan_stops parses the path and the error from the scanner's lines, once per directory")
ok(bbdata.scan_stops(_scanlog, exists=lambda w: w.startswith("G:")) == [("G:\\Music\\Father of All...", "3")],
   "a directory renamed since is a fix already made and is left out")
_slt = bbdata._scan_log_tail
bbdata._scan_log_tail = lambda limit=0: _scanlog
_isd = bbdata._win_isdir
bbdata._win_isdir = lambda w: True
try:
    _sk = dict(bbdata.health())
finally:
    bbdata._scan_log_tail = _slt; bbdata._win_isdir = _isd
ok("scanstop" in _sk and "2 directories" in _sk["scanstop"], "health() raises scanstop from the scan log: %r" % _sk.get("scanstop"))
ok(bbdata.scan_stops("") == [] and "scanstop" not in dict(bbdata.health()), "and not without failures")

# Nothing automatic runs bzcli before startapp.sh has launched the client:
# starting bzcli first boots Wine, and the boot starts a backup pass under the
# monitor's environment while the installer may still be running.
_launched = bbconfig._client_launched
bbconfig._client_launched = lambda: False
try:
    ok(bbconfig.ready() is False, "ready() is false until the client is launched")
    bbconfig._client_launched = lambda: True
    ok(bbconfig.ready() == bbconfig.available(), "and follows available() once it is")
finally:
    bbconfig._client_launched = _launched
bbconfig._launched.update(at=0.0, up=False)
ok(bbconfig._client_launched() is False, "no bzbui.exe on this machine, so the scan says not launched")

# The client is the process running bzbui.exe, not one that has the name among
# its arguments. startapp.sh's cp and grep both do, before the launch, and either
# one read as the client being up. The first two lines are as Wine shows them in
# the beta and the stable image.
_BB = b"/config/wine/drive_c/Program Files/Backblaze/"
for _cmd, _want, _what in (
        (_BB + b"bzbui.exe\0-noquiet\0\0\0\0", True, "a Unix path to the client"),
        (b"C:\\Program Files\\Backblaze\\bzbui.exe\0-noquiet\0", True, "a Windows path to the client"),
        (b"cp\0/config/wine/dosdevices/c:/bzextract/bzbui.exe\0" + _BB + b"\0", False, "startapp.sh copying it in"),
        (b"grep\0-aohE\0-4x\0" + _BB + b"bzbui.exe\0" + _BB + b"bzcli.exe\0", False, "startapp.sh's grep over the files"),
        (b"grep\0-q\0--\0bzbui.exe\0", False, "bb-health's grep"),
        (b"", False, "a process with no command line")):
    ok(bbconfig._is_client(_cmd) is _want, "%s %s the client running" % (_what, "is" if _want else "is not"))
_tool = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "bzbui.exe"])
try:
    bbconfig._launched.update(at=0.0, up=False)
    ok(bbconfig._client_launched() is False, "so the scan passes over a live process that only names the file")
finally:
    _tool.kill(); _tool.wait()
    bbconfig._launched.update(at=0.0, up=False)

# Quiet hours is the other thing that runs bzcli by itself. In a container
# started inside a window the pause went out before startapp.sh had started
# Wine, and wineserver then kept the container's variables instead of the
# Settings tab's switches. The gate is in the web service's poll, so this goes
# through that, with the clock and the client under the test's control. sch.last
# is filled in before the action's thread starts, so it shows a send at once.
sch, seen, rang = _scheduler()


def _poll(at, up):
    """One turn of the poll loop. Returns the last action the scheduler took."""
    bbconfig._client_launched = lambda: up
    sch.observe = lambda api: bbquiet.Scheduler.observe(sch, api, CONF, at)
    bbweb._after_snapshot(API_RUNNING)
    return sch.last and sch.last["action"]


_signed_in, bbdata.signed_in = bbdata.signed_in, lambda: False
_before = (bbweb._quiet, bbweb._refresh_client, bbweb.bbnotify.observe, bbconfig.available, bbconfig._client_launched)
bbweb._quiet, bbweb._refresh_client, bbweb.bbnotify.observe = sch, lambda: None, lambda api: []
bbconfig.available = lambda: True
try:
    _seq = bbweb._events_seq
    ok(_poll(IN, False) is None and not sch.active, "a start inside a window sends nothing before the client is up")
    ok(bbweb._events_seq == _seq + 1, "and the rest of the poll goes on without it")
    ok(_poll(IN + 20, True) is None and not sch.active, "nor to a client with no account, whose installer was closed")
    bbdata.signed_in = lambda: True
    ok(_poll(IN + 30, True) == "pause" and rang.wait(5) and seen == ["pause"], "the pause goes out once the client is up")
    rang.clear()
    ok(_poll(OUT, False) == "pause" and sch.active,
       "a window that ends while the client is down sends nothing, and the resume is still owed")
    ok(_poll(OUT + 600, True) == "backup-now" and rang.wait(5) and seen == ["pause", "backup-now"],
       "the resume goes out once the client is back")
    _poll(OUT + 602, True)
    ok(sch.acted_at == OUT + 600 and not sch.active, "and only once")
finally:
    (bbweb._quiet, bbweb._refresh_client, bbweb.bbnotify.observe, bbconfig.available, bbconfig._client_launched) = _before
    bbdata.signed_in = _signed_in

# ---- the licence in words, and an inherit in progress ----------------------------------
# The client's licence status is a token with a GMT stamp glued on. A date ahead
# is not a warning, and a date within two weeks or behind is.
_w = bbconfig.licence_words({"status": "expires_20261004001046"})
ok(_w["expires_on"] == "4 October 2026" and _w["label"].endswith("4 October 2026"),
   "expires_<stamp> reads as a date: %r" % _w["label"])
ok(bbconfig.licence_words({"status": "billing_active"})["days_left"] is None, "billing_active carries no date")
_far = time.strftime("expires_%Y%m%d%H%M%S", time.gmtime(time.time() + 40 * 86400))
_near = time.strftime("expires_%Y%m%d%H%M%S", time.gmtime(time.time() + 3 * 86400))
ok(bbconfig.health({"license": {"status": _far}}) == [], "a licence 40 days out is not a warning")
_k = bbconfig.health({"license": {"status": _near}})
ok(_k and _k[0][0] == "licence" and "3 days" in _k[0][1], "three days out is: %r" % _k)
_k = bbconfig.health({"license": {"status": "expires_20200101000000"}})
ok(_k and "expired on 1 January 2020" in _k[0][1], "and a date behind says expired")
_ibs = ('<status inherit_stage="tbs_downloading" prog_out_of_thousand="101" ibs_final_result="0" '
        'num_bytes_downloaded="230570094" tot_num_bytes_in_ibs_file="1024000000" '
        'current_clump_number="1" num_clumps_total="2" download_kbits_per_sec="57094" />')
_ih = bbdata.inherit(_ibs)
ok(_ih and _ih["pct"] == 10.1 and _ih["clumps"] == 2 and _ih["stage_label"] == "downloading the backup state",
   "the inherit progress file reads back: %r" % _ih)
ok(bbdata.inherit("") is None, "no progress file means no inherit")
# The file outlives the inherit and may never reach the done stage: a user's
# sat at tbs_after_files_swap, 60%, for days while passes ran.
_stuck = '<status inherit_stage="tbs_after_files_swap" prog_out_of_thousand="600" current_clump_number="4" num_clumps_total="4" />'
ok(bbdata.inherit(_stuck, file_mtime=1000.0, log_mtime=1000.0 + 7200, passes=True) is None,
   "a progress file an hour older than the transmit log, with a pass started since, is history")
ok(bbdata.inherit(_stuck, file_mtime=1000.0, log_mtime=1000.0 + 7200, passes=False) is not None,
   "but not when no pass has started: the client may just be slow")
ok(bbdata.inherit(_stuck, file_mtime=1000.0, log_mtime=1000.0 + 600, passes=True) is not None,
   "and not while the file is fresh: a live inherit rewrites it")
# The file outlives the inherit, reading done_success at 1000 an hour later.
ok(bbdata.inherit('<status inherit_stage="tbs_done_success" prog_out_of_thousand="1000" ibs_final_result="1" />') is None,
   "a finished inherit is not a reading")
_ih = bbdata.inherit('<status inherit_stage="tbs_done_failure" prog_out_of_thousand="600" ibs_final_result="2" />')
ok(_ih and _ih["failed"] and _ih["stage_label"].startswith("finished"), "a failed one stays visible: %r" % _ih["stage_label"])

# ---- the timeline summary line --------------------------------------------------------
# A multi-part row's time stamp moves with every part and its bytes accumulate, so a
# summary that keyed rows on (name, time) counted each part as a new file carrying the
# running total. A live container reported 11.5 TB for a spell that sent about 1 TB.
import bbtimeline
_PART = 35 * 1048576
def _tx(rows):
    return {"ok": True, "state": "Transmitting", "rate_bytes_per_sec": 4e6, "threads": 4,
            "files": {"recent": rows}}
def _bundle(i, total=6):
    return {"name": "D:\\big.mkv", "time": "12:%02d:00" % i, "chunked": True,
            "parts": {"done": i, "total": total}, "bytes": _PART * i, "seconds": 60 * i}
tl = bbtimeline.Timeline()
# The state turns to Transmitting seconds before the first part lands, so the
# poll that opens a spell carries no fresh rows.
tl.observe(_tx([]), now=1000)
for i in range(1, 7):
    tl.observe(_tx([_bundle(i)]), now=1000 + 60 * i)
tl.observe(_tx([_bundle(6), {"name": "D:\\small.jpg", "time": "12:07:00", "chunked": False,
                             "bytes": 2 * 1048576, "seconds": 1, "kbit_per_sec": 1,
                             "measured": True}]), now=1420)
tl.observe({"ok": True, "state": "Idle"}, now=1600)
line = [e["note"] for e in tl.listing() if e["note"]][-1]
ok(line.startswith("Uploaded 2 files (212.0 MB)"),
   "a six-part file is one file at its final size, not six at a running total: %r" % line)
# A bundle already landing parts when the spell starts contributes only its growth.
tl = bbtimeline.Timeline()
tl.observe(_tx([_bundle(2)]), now=2000)                 # spell opens with 2 parts down
tl.observe(_tx([_bundle(5)]), now=2060)
tl.observe({"ok": True, "state": "Idle"}, now=2200)
line = [e["note"] for e in tl.listing() if e["note"]][-1]
ok(line.startswith("Uploaded 1 file (105.0 MB)"),
   "a bundle in flight at spell start counts only the parts landed since: %r" % line)
tl = bbtimeline.Timeline()
tl.observe(_tx([_bundle(6)]), now=3000)                 # already complete: earlier spell's
tl.observe(_tx([_bundle(6)]), now=3060)
tl.observe({"ok": True, "state": "Idle"}, now=3200)
line = [e["note"] for e in tl.listing() if e["note"]][-1]
ok(line.startswith("Uploaded 0 files in"),
   "a bundle finished before the spell is not counted: %r" % line)

# The report that a small file was already held can land a poll after its row.
def _small(i, dedup, name="a.jpg"):
    return {"id": i, "name": name, "time": "12:00:01", "chunked": False, "measured": False, "dedup": dedup}
tl = bbtimeline.Timeline()
tl.observe(_tx([]), now=4000)
tl.observe(_tx([_small(1, False)]), now=4002)
tl.observe(_tx([_small(1, True)]), now=4004)
tl.observe({"ok": True, "state": "Idle"}, now=4006)
tl.observe({"ok": True, "state": "Idle"}, now=4100)
line = [e["note"] for e in tl.listing() if e["note"]][-1]
ok(line.startswith("Uploaded 0 files in 4s, 1 already backed up"),
   "a file marked as held a poll late is not also counted as sent: %r" % line)
ok([e["at"] for e in tl.listing()] == [4000, 4004, 4006],
   "a spell's summary goes where it ended, not after what came next: %r" % [e["at"] for e in tl.listing()])
# Two files of one name finished in the same second.
tl = bbtimeline.Timeline()
tl.observe(_tx([]), now=5000)
tl.observe(_tx([{"id": i, "name": "IMG_0001.jpg", "time": "12:00:01", "chunked": False, "bytes": n * 1048576,
                 "measured": True} for i, n in ((7, 5), (8, 7))]), now=5002)
tl.observe({"ok": True, "state": "Idle"}, now=5100)
line = [e["note"] for e in tl.listing() if e["note"]][-1]
ok(line.startswith("Uploaded 2 files (12.0 MB)"), "two files of one name in one second are two files: %r" % line)
_rows = bbweb.api_v1_payload({"recent": [
    {"id": 7, "chunked": False, "name": "a.jpg", "thr": 1, "t": "12:00:01", "bytes": 5, "secs": 1, "kbit": 1}],
    "sess": 0})
ok(_rows["files"]["recent"][0].get("id") == 7, "the row's id reaches the timeline")

# ---- notifications ----------------------------------------------------------------------
import bbnotify

bbnotify.CONF = os.path.join(FIX, "bb-api", "notify.json")
bbnotify.STATE = os.path.join(FIX, "bb-api", "notify-state.json")
bbnotify.BB_HEALTH = os.path.join(FIX, "no-such-bb-health")

# An endpoint is the only place a person can make the container issue an outbound
# request with a body and headers of their choosing, so the addresses that mean
# "me" are closed before a socket is ever opened. Numeric hosts throughout: this
# test resolves nothing and connects to nothing.
_opened = []
# Below urlopen(), so a stub also covers an opener the module builds for itself.
_Director = bbnotify.urllib.request.OpenerDirector
_real_open = _Director.open


class _Resp:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _open_stub(answer):
    def stub(self, req, data=None, timeout=None):
        _opened.append(req.full_url)
        if isinstance(answer, Exception):
            raise answer
        return _Resp(answer)
    return stub


def _send(url, answer=204, kind="webhook"):
    ep = {"id": "e1", "label": "test", "kind": kind, "url": url, "auth": "none"}
    _Director.open = _open_stub(answer)
    log = io.StringIO()
    try:
        with contextlib.redirect_stderr(log):
            res = bbnotify.send_once(ep, "frozen", "Title", "Message", {"event": "frozen"})
    finally:
        _Director.open = _real_open
    return res, log.getvalue()


VOCABULARY = ("delivered", "rejected by the endpoint", "not reachable")

for url, what in [("http://127.0.0.1:8099/hook", "loopback"),
                  ("http://[::1]:8099/hook", "IPv6 loopback"),
                  ("http://[::ffff:127.0.0.1]/hook", "loopback wearing an IPv6 shape"),
                  ("http://169.254.169.254/latest/meta-data/", "the metadata service"),
                  ("http://0.0.0.0/hook", "the unspecified address")]:
    _opened[:] = []
    (sent, detail), _log = _send(url)
    ok(sent is False, "send_once refuses %s" % what)
    ok(not _opened, "and opens no connection to %s" % what)
    ok(detail.startswith("refused: "), "saying it refused rather than what answered")

_opened[:] = []
(sent, detail), _log = _send("http://192.168.1.50:8080/hook")
ok(sent and detail == "delivered", "a LAN endpoint is allowed, because ntfy is usually on one")
ok(_opened == ["http://192.168.1.50:8080/hook"], "and it is the URL that was checked")

# The detail is read back through GET /manage/notify, so a status code per host
# would be a probe of whatever the URL points at. The number goes to the log.
(sent, detail), log = _send("http://192.0.2.10/hook", answer=403)
ok(sent is False and detail == "rejected by the endpoint", "a refusal says only that")
ok("403" not in detail and "HTTP 403" in log, "the code goes to the container log instead")
(sent, detail), log = _send("http://192.0.2.10/hook",
                            answer=urllib.error.URLError("Connection refused"))
ok(sent is False and detail == "not reachable", "an unreachable endpoint says only that")
ok("Connection refused" in log, "with the reason in the log")
(sent, detail), log = _send("http://192.0.2.10/hook",
                            answer=urllib.error.HTTPError("u", 401, "no", {}, None))
ok(sent is False and detail == "rejected by the endpoint", "an HTTP error is the same word")
_details = [_send("http://192.0.2.10/hook", answer=a)[0][1] for a in (204, 200, 403)]
ok(all(d in VOCABULARY for d in _details),
   "every detail from a reachable endpoint is one of the three fixed words")
ok(_send("http://127.0.0.1/x")[0][1].split(":")[0] == "refused",
   "and a blocked one is a refused: string")

# A redirect used to be followed as a GET with no body: the endpoint read as
# delivered, nothing was published, and the token went to the new address, which
# could be one the container refuses. Real servers, so urllib's own redirect
# handling is under test, and only the first is excused from the loopback check.
import http.server

_hits = []


class _Hop(http.server.BaseHTTPRequestHandler):
    def _answer(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        _hits.append((self.server.name, self.command, self.path, self.headers.get("Authorization")))
        self.send_response(self.server.code)
        if self.server.location:
            self.send_header("Location", self.server.location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST = _answer

    def log_message(self, *a):
        pass


def _server(name):
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Hop)
    srv.name, srv.code, srv.location = name, 200, None
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


_first, _second = _server("first"), _server("second")
_first_url = "http://127.0.0.1:%d/hook" % _first.server_port
_second_at = "127.0.0.1:%d" % _second.server_port
_blocked_before = bbnotify.blocked_address
bbnotify.blocked_address = lambda url: None if url == _first_url else _blocked_before(url)


def _hop(code, location):
    _hits[:] = []
    _first.code, _first.location = code, location
    ep = {"id": "hop", "label": "hop", "kind": "ntfy", "url": _first_url, "auth": "bearer", "token": "TOKEN123"}
    log = io.StringIO()
    with contextlib.redirect_stderr(log):
        res = bbnotify.test("hop", {"endpoints": [ep]})
    return res, log.getvalue()


try:
    ok(_hop(200, None)[0] == (True, "delivered"), "an endpoint that answers itself is delivered to")
    for _code in (301, 302, 303, 307, 308):
        (sent, detail), log = _hop(_code, "http://%s/topic" % _second_at)
        ok(sent is False, "a %d is not a delivery" % _code)
        ok([h[0] for h in _hits] == ["first"], "and nothing is sent on to where it points: %r" % _hits)
        ok("http://%s/topic" % _second_at in detail and "http://%s/topic" % _second_at in log,
           "the page and the log both name the address: %r" % detail)
    _hits.clear(); _waits, bbnotify.RETRY_AFTER = bbnotify.RETRY_AFTER, (0, 0, 0)
    with contextlib.redirect_stderr(io.StringIO()):
        bbnotify._deliver({"id": "hop", "label": "hop", "kind": "ntfy", "url": _first_url, "auth": "none", "token": ""}, "test", "t", "m", {})
    bbnotify.RETRY_AFTER = _waits
    ok(len(_hits) == 1, "a redirect is not sent again: %r" % _hits)
    ok("http://%s/topic" % _second_at in (bbnotify.delivery_state()["hop"]["detail"] or ""),
       "the endpoint's last delivery carries it too")
    (sent, detail), log = _hop(302, "http://me:pw@%s/topic?token=abc" % _second_at)
    ok("%s/topic" % _second_at in detail and not any(s in detail + log for s in ("me:pw", "token=abc", "TOKEN123")),
       "the address is shown without a password, a query or the token: %r" % detail)
    ok("after the ? not shown" in detail, "and says that it left a query out, so nobody drops theirs")
    ok(_first_url + "/" in _hop(301, "/hook/")[0][1],
       "a relative redirect is shown as a whole address")
    (sent, detail), log = _hop(302, "https://a.example/\x1b[31m" + "x" * 5000)
    ok(sent is False and "\x1b" not in detail + log and len(detail) < 400, "the far end's text is bounded and printable")
    ok(_hop(302, None)[0] == (False, "rejected by the endpoint"), "a redirect to nowhere is a plain rejection")
finally:
    bbnotify.blocked_address = _blocked_before
    for _srv in (_first, _second):
        _srv.shutdown()
        _srv.server_close()

# A blank token on a known endpoint keeps the stored one, which let a changed URL
# take it to another host, and left no way to remove one.
def _resave(url, was="https://192.0.2.10/hook", kind="webhook", auth="bearer", **more):
    """The stored token after an endpoint is saved again with a blank token box,
    or the refusal's text."""
    first = {"id": "tk", "label": "phone", "kind": kind, "url": was, "auth": auth if kind == "gotify" else "bearer",
             "token": "S3CRET"}
    bbnotify.save({"endpoints": [first]})
    try:
        bbnotify.save({"endpoints": [dict(first, url=url, auth=auth, token="", **more)]})
    except ValueError as exc:
        ok(bbnotify.load()["endpoints"][0]["url"] == was, "a refused change leaves the endpoint as it was")
        return "refused: %s" % exc
    return bbnotify.load()["endpoints"][0]["token"]


for _was, _url, _what in [
        ("https://192.0.2.10/hook", "https://192.0.2.10/other", "a new path"),
        ("https://192.0.2.10/hook", "https://192.0.2.10:443/hook", "the default port written out"),
        ("http://192.0.2.10:8080/hook", "https://192.0.2.10/hook", "the same host moving to https")]:
    ok(_resave(_url, _was) == "S3CRET", "the stored token is kept for %s" % _what)
for _was, _url, _what in [
        ("https://192.0.2.10/hook", "https://198.51.100.7/hook", "another host"),
        ("https://192.0.2.10/hook", "https://192.0.2.10:9/hook", "another port"),
        ("https://192.0.2.10/hook", "http://192.0.2.10/hook", "plain http"),
        ("https://192.0.2.10/hook", "https://192.0.2.10:x/hook", "a port that is not a number")]:
    _got = _resave(_url, _was)
    ok(_got.startswith("refused: ") and "phone" in _got and "token again" in _got and "S3CRET" not in _got,
       "the stored token does not follow the endpoint to %s: %r" % (_what, _got))
ok(_resave("https://198.51.100.7/hook", kind="gotify", auth="none").startswith("refused: "),
   "nor a Gotify one, which is sent whatever the auth says")
ok(_resave("https://198.51.100.7/hook", clear_token=True) == "", "clearing it lets the address change")
ok(_resave("https://192.0.2.10/hook", clear_token=True) == "", "a stored token can be cleared")
ok(_resave("https://192.0.2.10/hook", kind="gotify", auth="none", clear_token=True) == "", "a Gotify one too")
ok(_resave("https://192.0.2.10/hook", kind="gotify", auth="none") == "S3CRET", "and otherwise a Gotify one is kept")
ok(_resave("https://192.0.2.10/hook", auth="none") == "", "no auth means no token is kept")
ok(_resave("https://198.51.100.7/hook", auth="none") == "", "and then the address can change")
os.unlink(bbnotify.CONF)

# The store is on the user's appdata share and can be unwritable. observe()
# rebuilds its baseline from disk on every poll, so a store that cannot be
# written at all used to mean prev was always None and nothing ever fired again,
# with nothing logged. A directory whose parent is a file cannot be created by anyone,
# including root, which is what makes this reproduce wherever the tests run.
_broken = os.path.join(FIX, "a-file-not-a-directory")
with open(_broken, "w", encoding="utf-8") as fh:
    fh.write("x")
_dir_before = bbapi.DIR
bbapi.DIR = os.path.join(_broken, "bb-api")
bbnotify.STATE = os.path.join(bbapi.DIR, "notify-state.json")
bbnotify._state_mem.clear()
bbnotify._state_warned = False
NCONF = {"endpoints": [], "events": {k: True for k, _, _, _ in bbnotify.EVENTS},
         "skipped_threshold": 1}


def _api(frozen, client="10.0.1.1069"):
    return {"ok": True, "health": [{"kind": "frozen"}] if frozen else [],
            "skipped_files": {"total": 0}, "paused": False, "build": "1",
            "client": {"version": client}}


_delivered = []
_log = io.StringIO()
with contextlib.redirect_stderr(_log):
    first = bbnotify.observe(_api(False), NCONF, deliver=lambda *a: _delivered.append(a))
    second = bbnotify.observe(_api(True), NCONF, deliver=lambda *a: _delivered.append(a))
    third = bbnotify.observe(_api(True), NCONF, deliver=lambda *a: _delivered.append(a))
    fourth = bbnotify.observe(_api(False), NCONF, deliver=lambda *a: _delivered.append(a))
ok(not os.path.exists(bbnotify.STATE), "the state file could not be written")
ok(first == [], "the first observation records a baseline and fires nothing")
ok([f[0] for f in second] == ["frozen"], "a freeze still fires with the store unwritable")
ok(third == [], "and does not fire again while it holds")
ok([f[0] for f in fourth] == ["frozen"], "the clearing event fires too")
ok(_log.getvalue().count("notification state cannot be saved") == 1,
   "the unwritable store is reported once, not once per poll")
ok("frozen" in _delivered[0][1], "the fired event reaches the delivery function")
bbapi.DIR = _dir_before

# The same sequence with a working store, so the disk path is covered as well.
bbnotify.STATE = os.path.join(FIX, "bb-api", "notify-state.json")
bbnotify._state_mem.clear()
try:
    os.unlink(bbnotify.STATE)
except OSError:
    pass
ok(bbnotify.observe(_api(False), NCONF, deliver=lambda *a: None) == [],
   "a writable store also fires nothing on the first observation")
ok(os.path.exists(bbnotify.STATE), "and the baseline is on disk")
_mtime = os.stat(bbnotify.STATE).st_mtime_ns
ok(bbnotify.observe(_api(False), NCONF, deliver=lambda *a: None) == [],
   "an identical poll fires nothing")
ok(os.stat(bbnotify.STATE).st_mtime_ns == _mtime,
   "and does not rewrite the store, which was 43,000 atomic replaces a day")
# The client version is recorded with the baseline, so a change against it
# fires like a container build change does. A reading with no version yet is
# unknown, not a change, and does not fire or erase what was recorded.
_ev = bbnotify.observe(_api(False, client="10.0.3.1075"), NCONF, deliver=lambda *a: None)
ok([e[0] for e in _ev] == ["client"] and "10.0.3.1075" in _ev[0][2] and "10.0.1.1069" in _ev[0][2],
   "a client version change fires one event naming both versions: %r" % _ev)
ok(bbnotify.observe(_api(False, client="10.0.3.1075"), NCONF, deliver=lambda *a: None) == [],
   "and not again while it holds")
ok(bbnotify.observe(_api(False, client=None), NCONF, deliver=lambda *a: None) == [],
   "a reading without a version is not a change")
ok(bbnotify.observe(_api(False, client="10.0.3.1075"), NCONF, deliver=lambda *a: None) == [],
   "and the recorded version survives it")



def _events(*seen):
    """What each payload fires, from a baseline of nothing wrong. Each item is
    (payload changes, bb-health's verdict, skipped threshold), and the time when
    that matters."""
    bbnotify._state_mem.clear()
    if os.path.exists(bbnotify.STATE):
        os.unlink(bbnotify.STATE)
    out = []
    before = bbnotify.health_verdict, bbnotify.BB_HEALTH
    bbnotify.BB_HEALTH = __file__           # only has to exist
    try:
        for api, verdict, thr, *at in (({}, "OK", 1),) + seen:
            bbnotify.health_verdict = lambda: verdict
            out.append([(t, m) for _, t, m in bbnotify.observe(
                dict(_api(False), **api), dict(NCONF, skipped_threshold=thr), deliver=lambda *a: None,
                now=at[0] if at else None)])
    finally:
        bbnotify.health_verdict, bbnotify.BB_HEALTH = before
    return out[1:]


# bb-health answers a moment after the first poll, so a restart during a stall
# used to say it had cleared and then raise it again.
_got = _events(({}, "HANG 25 min", 1), ({}, None, 1), ({}, "HANG 26 min", 1), ({}, None, 1), ({}, "OK", 1))
ok([[t for t, _ in g] for g in _got] == [["Backup stalled"], [], [], [], ["Backup stalled cleared"]],
   "a missing bb-health verdict neither clears nor repeats a stall: %r" % _got)
_health_before, _run_before = (bbnotify.BB_HEALTH, dict(bbnotify._health)), bbnotify.subprocess.run
try:
    bbnotify._health["verdict"] = "HANG 25 min"
    bbnotify.BB_HEALTH = os.path.join(FIX, "no-such-bb-health")
    bbnotify._run_health()
    ok(bbnotify._health["verdict"] == "HANG 25 min", "a bb-health that cannot be run leaves the last verdict standing")

    def _timeout(*a, **kw):
        raise subprocess.TimeoutExpired("bb-health", 30)
    bbnotify.subprocess.run = _timeout
    bbnotify._run_health()
    ok(bbnotify._health["verdict"] == "HANG 25 min", "and so does one that takes too long")
finally:
    bbnotify.subprocess.run = _run_before
    bbnotify.BB_HEALTH = _health_before[0]
    bbnotify._health.update(_health_before[1])

# Every event the page offers as clearing has to be able to fire, and to say
# something. The lock one never fired, and the scan one's text was its key.
_kind = lambda k: {"health": [{"kind": k}]}
for _k, _word in (("lostlock", "four-hour lock"), ("scanstop", "directory"), ("stale", "completed"), ("frozen", "frozen")):
    _on, _off = _events((_kind(_k), "OK", 1), ({}, "OK", 1))
    ok(len(_on) == 1 and _word in _on[0][1], "%s fires with a sentence: %r" % (_k, _on))
    ok(len(_off) == 1 and _off[0][0].endswith(" cleared") and _word in _off[0][1], "and clears with one: %r" % _off)

_sk = lambda n: {"skipped_files": {"total": n}}
_got = _events((_sk(10), "OK", 5), (_sk(4), "OK", 5), (_sk(10), "OK", 5), (_sk(10), "OK", 50),
               (_sk(10), "OK", 5), (_sk(1), "OK", 5), (_sk(10), "OK", 5), (_sk(0), "OK", 5))
ok([g[0][1] for g in _got[1::2]] == ["4 files are still skipped, below your threshold of 5.",
                                     "10 files are still skipped, below your threshold of 50.",
                                     "1 file is still skipped, below your threshold of 5.",
                                     "No files are skipped any more."],
   "the end of the skipped-files event says how many are left: %r" % _got[1::2])
bbnotify._state_mem.clear()
os.unlink(bbnotify.STATE)
bbnotify.observe(_api(False, client="10.0.3.1075"), NCONF, deliver=lambda *a: None)

# Nothing that names a file may leave the container, whatever the payload holds.
msg = bbnotify._message("skipped", {"skipped_total": 120},
                        {"skipped_files": {"total": 120, "top_reason": "CANNOT_READ",
                                           "sample": "C:\\Jane\\payslip.pdf"}})
ok("payslip" not in msg and "120 files skipped" in msg,
   "the skipped message carries a count and a reason, never a path")

# The Test button. nginx, or a login that has run out, can answer with something
# other than JSON, and the line has to stop saying that a test is being sent.
_TEST_JS = r"""
var on, note = {textContent: ''}, src = require('fs').readFileSync(0, 'utf8');
global.document = {getElementById: function(id){
  return id === 'notify-msg' ? note : {addEventListener: function(ev, f){ on = f; }}; }};
global.fetch = function(){ return Promise.resolve({ok: false, json: function(){ return Promise.reject(new SyntaxError('<html>')); }}); };
process.on('unhandledRejection', function(){});
(0, eval)(src);
on({target: {classList: {contains: function(c){ return c === 'ep-test'; }},
             closest: function(){ return {querySelector: function(){ return {value: 'a'}; }}; }}});
setTimeout(function(){ console.log(note.textContent); }, 50);
"""
if shutil.which("node"):
    _post_js = re.search(r"^function post\(.*?^}\n", bbweb.SETTINGS_HTML, re.S | re.M).group(0)
    _click_js = re.search(r"^document\.getElementById\('endpoints'\)\.addEventListener\('click'.*?^}\);\n",
                          bbweb.SETTINGS_HTML, re.S | re.M).group(0)
    _said = subprocess.run(["node", "-e", _TEST_JS], input=_post_js + _click_js, capture_output=True, text=True,
                           timeout=60).stdout.strip()
    ok("could not be run" in _said, "a test that gets no proper answer says so: %r" % _said)
else:
    print("SKIP the notification Test button: no node here")

# ---- what nginx does with the service's answers -----------------------------------------
import bbctl
with open(os.path.join(HERE, "..", "rootfs", "etc", "nginx-bb-monitor.conf"), encoding="utf-8") as fh:
    _nginx = re.sub(r"^\s*#.*", "", fh.read(), flags=re.M)
ok("proxy_intercept_errors" not in _nginx, "an error the service sends reaches the caller as it was sent")


def _waits(path):
    """proxy_read_timeout for a path: the nested location that matches it, or the
    location around that one."""
    outer = max((m for m in re.finditer(r"^location (/\S*) \{(.*?)^\}", _nginx, re.S | re.M)
                 if path.startswith(m.group(1))), key=lambda m: len(m.group(1))).group(2)
    for pattern, block in re.findall(r"location ~ (\S+) \{(.*?)\}", outer, re.S):
        if re.search(pattern, path):
            outer = block
            break
    return int(re.search(r"proxy_read_timeout (\d+)s;", outer).group(1))


# A call that times out is given 5 more seconds to be cleaned up. A saved setting
# is the write, a sweep of the paths it may have to queue behind, and its own.
_control = bbctl.TIMEOUT + 5
_setting = (bbconfig.TIMEOUT + 5) * (1 + 2 * len(bbconfig.PATHS))
# An import writes every setting, and can need a second sweep of its own.
_import = (bbconfig.TIMEOUT + 5) * (len(bbconfig.WRITABLE) + 3 * len(bbconfig.PATHS))
for _p, _need in (("/monitor/manage/control/pause", _control), ("/api/v1/control/backup-now", _control),
                  ("/monitor/manage/client", _setting), ("/api/v1/client", _setting),
                  ("/monitor/manage/settings/import", _import)):
    ok(_waits(_p) > _need, "nginx waits %ds for %s, which can take %ds" % (_waits(_p), _p, _need))
ok(_waits("/monitor/") == 30 and _waits("/monitor/manage/status") == 30 and _waits("/api/v1/status") == 30,
   "and gives up on everything else as soon as before")


# ---- dismissed warnings ---------------------------------------------------------------
# A key is the only thing this store holds, and it is written to a file in the
# same directory as the key store, so a key that could carry a path separator or
# a dot segment would be a way of naming a file through a route that looks like a
# warning. The pattern is the whole of that defence, so it is tested directly.
import bbdismiss

bbdismiss.STORE = os.path.join(FIX, "bb-api", "dismissed.json")
bbdismiss.reset()

ok(bbdismiss.keys() == frozenset(), "nothing is dismissed to begin with")
ok(bbdismiss.listing() == [], "and the listing is empty")
bbdismiss.dismiss("licence", "Backblaze reports the licence as trial_expired")
ok(bbdismiss.keys() == frozenset({"licence"}), "a dismissed kind is in the key set")
bbdismiss.dismiss("selection:D:\\", "D:\\ is set to back up nothing")
ok(bbdismiss.keys() == frozenset({"licence", "selection:D:\\"}),
   "and so is a dismissed drive")
_listing = bbdismiss.listing()
ok([r["key"] for r in _listing] == ["licence", "selection:D:\\"],
   "the listing is oldest first, which is the order they were accepted in")
ok(_listing[0]["text"] == "Backblaze reports the licence as trial_expired",
   "the wording travels with the key, so Settings can say what was dismissed")
ok(all(isinstance(r["at"], int) and r["at"] > 0 for r in _listing),
   "every entry records when it was dismissed")
# Hidden kinds: a preference, kept through a reset, and reported through keys()
# so every consumer that already checks a kind suppresses it. The listing is
# the dismissals alone, because that is the log a reset clears.
bbdismiss.set_hidden(["stale", "selection"])
ok(bbdismiss.hidden() == frozenset({"stale", "selection"}), "hidden kinds are recorded")
ok({"stale", "selection", "licence"} <= set(bbdismiss.keys()), "keys() carries hidden kinds and dismissals together")
ok([r["key"] for r in bbdismiss.listing()] == ["licence", "selection:D:\\"], "the listing is dismissals only")
bbdismiss.reset()
ok(bbdismiss.listing() == [] and bbdismiss.hidden() == frozenset({"stale", "selection"}),
   "a reset forgets dismissals and keeps the hidden kinds")
try:
    bbdismiss.set_hidden(["../x"]); ok(False, "a bad kind is refused")
except ValueError:
    ok(True, "a bad kind is refused")
bbdismiss.set_hidden([])
bbdismiss.dismiss("licence", "Backblaze reports the licence as trial_expired")
bbdismiss.dismiss("selection:D:\\", "D:\\ is set to back up nothing")
ok(oct(os.stat(bbdismiss.STORE).st_mode & 0o777) == "0o600",
   "the store is owner-only, like the key file beside it")
bbdismiss.reset()
ok(bbdismiss.keys() == frozenset() and bbdismiss.listing() == [], "reset forgets all of it")
ok(not os.path.exists(bbdismiss.STORE), "and takes the file with it")
ok(bbdismiss.reset() is True, "resetting a store that was never written is not an error")

for bad in ("../x", "selection:/etc", "", "selection:d:\\", "selection:D:",
            "Licence", "licence:", "selection:D:\\..\\x", "a b"):
    ok(raises(bbdismiss.dismiss, bad), "dismiss() refuses %r" % bad)
ok(bbdismiss.keys() == frozenset(), "and none of them reached the store")
ok(bbdismiss.key_for("selection", "D:\\") == "selection:D:\\",
   "key_for builds the drive key the page is handed")
ok(bbdismiss.key_for("licence") == "licence", "and a bare kind is its own key")

# A dismissal is a line the container wrote about a warning whose wording came
# from Backblaze, so it is bounded and on one line for the same reason a key
# label is: it is read back into the Settings tab.
bbdismiss.dismiss("frozen", "x" * 400 + "\nsecond line")
ok(len(bbdismiss.listing()[0]["text"]) == 200
   and "\n" not in bbdismiss.listing()[0]["text"],
   "the recorded wording is one bounded line")
bbdismiss.reset()

# C: is the Wine prefix and Z: is Wine's mapping of the container root. Neither
# is the user's data, so neither is the fault behind "No files are selected".
# Z: is found by following the link rather than by being named, so the test
# builds the link the same way a prefix does.
bbconfig.PREFIX = os.path.join(FIX, "wine")
os.makedirs(os.path.join(bbconfig.PREFIX, "dosdevices"), exist_ok=True)
os.makedirs(os.path.join(FIX, "share"), exist_ok=True)
os.symlink("/", os.path.join(bbconfig.PREFIX, "dosdevices", "z:"))
os.symlink(os.path.join(FIX, "share"), os.path.join(bbconfig.PREFIX, "dosdevices", "d:"))
sysd = bbconfig.drive_selection({"drive_filters": [
    {"dir": "c:\\", "whichfiles": "none"},
    {"dir": "z:\\", "whichfiles": "none"},
    {"dir": "d:\\", "whichfiles": "none"},
]})
ok(sysd["C:\\"]["system"] is True, "C: is the container's drive")
ok(sysd["Z:\\"]["system"] is True, "so is the letter the prefix maps to /")
ok(sysd["D:\\"]["system"] is False, "a mounted share is not")
ok(all(r["backed_up"] is False for r in sysd.values()),
   "and marking a drive as the container's own does not change what it backs up")

# The alerting gauge is the one that has to go quiet, because an alert on a
# state somebody has accepted fires for as long as that state lasts.
_metrics = bbweb.metrics_text({
    "ok": True,
    "health": [{"kind": "licence", "text": "Backblaze reports the licence as trial_expired",
                "key": "licence", "dismissed": True},
               {"kind": "frozen", "text": "Backblaze has safety-frozen this backup",
                "key": "frozen", "dismissed": False}],
})
ok('bb64_health_warning{kind="licence"} 0' in _metrics,
   'a dismissed warning reads 0 on health_warning')
ok('bb64_health_dismissed{kind="licence"} 1' in _metrics,
   'and 1 on health_dismissed, so a dashboard can still show it')
ok('bb64_health_warning{kind="frozen"} 1' in _metrics,
   'a warning nobody dismissed still reads 1')
ok('bb64_health_dismissed{kind="frozen"} 0' in _metrics,
   'and 0 on the other gauge')
ok('bb64_health_dismissed{kind="stale"} 0' in _metrics,
   'every kind gets both gauges, so neither series appears and disappears')

print()
# ---- recovery log: actions reach the timeline and the notifications ---------------
_rl = os.path.join(FIX, "recovery.log")
open(_rl, "w").write("1700000100\twatchdog\trecovered: killed push children [12] and the pass [11]\n"
                     "not a line\n1700000400\tservice\tbzserv has stopped - starting it again\n")
_rl_before = bbdata.RECOVERY_LOG; bbdata.RECOVERY_LOG = _rl
try:
    _ev = bbdata.recovery_events()
    _ev2 = bbdata.recovery_events(since=1700000100)
finally:
    bbdata.RECOVERY_LOG = _rl_before
ok([e["source"] for e in _ev] == ["watchdog", "service"] and _ev[0]["at"] == 1700000100, "recovery events parse, malformed lines skipped: %r" % _ev)
ok([e["at"] for e in _ev2] == [1700000400], "since= returns only newer events")
_tl = bbtimeline.Timeline()
ok(len(_tl.add_recovery(_ev)) == 2 and _tl.entries[0]["level"] == "warn" and _tl.entries[0]["note"].startswith("watchdog: "),
   "recovery actions become warning-level timeline rows")
ok(_tl.add_recovery(_ev) == [], "and are not added twice")
_r_api = lambda evs: dict(_api(False), recovery=evs)
_rec_ev1 = [{"at": 1700000100, "source": "watchdog", "text": "recovered: stopped the pass"}]
_rec_ev2 = _rec_ev1 + [{"at": 1700000900, "source": "service", "text": "bzserv has stopped - starting it again"}]
bbnotify.observe(_r_api(_rec_ev1), NCONF, deliver=lambda *a: None)
_fired = bbnotify.observe(_r_api(_rec_ev2), NCONF, deliver=lambda *a: None)
ok([f[0] for f in _fired] == ["recovery"] and "service: bzserv has stopped" in _fired[0][2],
   "a new recovery action fires one notification with its text: %r" % _fired)
ok(bbnotify.observe(_r_api(_rec_ev2), NCONF, deliver=lambda *a: None) == [], "and not again")

# ---- container memory: the processes' memory, with the cache beside it -------------
# docker stats charges the page cache to the container, and a dedup scan reads
# every file, so a user saw 36 GB there while the host called most of it free.
_cg = os.path.join(FIX, "cg2"); os.makedirs(_cg, exist_ok=True)
open(_cg + "/memory.current", "w").write("38654705664\n")            # 36 GiB charged
open(_cg + "/memory.max", "w").write("max\n")
open(_cg + "/memory.stat", "w").write("anon 6442450944\nfile 32212254720\ninactive_file 1073741824\n")
_cg2_before = bbdata.CG2; bbdata.CG2 = _cg
try:
    _m = bbdata.mem_info(64 * 1024 ** 3)
finally:
    bbdata.CG2 = _cg2_before
ok(_m is not None and _m[0] == 6442450944 and _m[3] == 32212254720 and _m[1] == 64 * 1024 ** 3,
   "memory used is the processes' own 6 GiB, with the 30 GiB page cache reported beside it: %r" % (_m,))

# ---- settings export and import -------------------------------------------------
# One file for everything the container keeps for itself. Exported from one
# store directory and imported into a fresh one, the second must hold the same
# records. The secrets travel only under a passphrase, and a newer file is refused.
import bbsettings
def _point(dirpath):
    bbapi.DIR = dirpath; bbapi.KEYS = dirpath + "/keys.json"; bbapi.LOCK = dirpath + "/.lock"
    bbapi.SETTINGS = dirpath + "/settings.json"; bbnotify.CONF = dirpath + "/notify.json"
    bbnotify.STATE = dirpath + "/notify-state.json"; bbquiet.CONF = dirpath + "/quiet.json"
    bbdismiss.STORE = dirpath + "/dismissed.json"; bbdismiss._cache = None
_src = os.path.join(FIX, "xfer-src"); _dst = os.path.join(FIX, "xfer-dst")
os.makedirs(_src); os.makedirs(_dst)
import bbrecover, bbdoctor, bbexclude, bbmounts, bbwine
bbwine.REGISTRY = os.path.join(HERE, "..", "rootfs", "usr", "local", "share", "bb64", "wine-switches.tsv")
def _point_recover(dirpath):
    bbwine.STORE = dirpath + "/wine-switches.json"; bbwine.MANIFEST = dirpath + "/bb64-patches"
    bbwine.APPLIED = dirpath + "/ws-applied"; bbwine.CLIENT_VERSION = dirpath + "/bzserv_version.txt"
    bbrecover.STORE = dirpath + "/watchdog.json"; bbrecover.STATE = dirpath + "/wd-state"
    bbmounts.STORE = dirpath + "/mountpoints.json"; bbmounts.APPLIED = dirpath + "/mp-applied"
    bbmounts.DOSDEVICES = dirpath + "/dosdevices"
    bbdoctor.STORE = dirpath + "/doctor.json"
    bbexclude.FILE = dirpath + "/bzexcluderules_editable.xml"

# ---- the client's XML exclusion rules -------------------------------------------------------
# The file is the client's: the rules it wrote and hand edits stay byte for byte, and only the
# block between the two markers is rewritten.
_CLIENT_XML = ('<?xml version="1.0" encoding="UTF-8" ?>\n<bzexclusions>\n'
               '<!-- This block is for Internet Explorer history and cache files -->\n'
               '<excludefname_rule plat="win" osVers="*"  ruleIsOptional="t" skipFirstCharThenStartsWith=":\\Users\\" '
               'contains_1="*" contains_2="*" doesNotContain="*" endsWith="\\cookies\\index.dat" hasFileExtension="dat" />\n'
               '</bzexclusions>\n')
bbexclude.FILE = os.path.join(FIX, "bzexcluderules_editable.xml")
ok(bbexclude.load() == {"present": False, "rules": [], "other": 0, "file": bbexclude.FILE},
   "no file yet: nothing to list, and the page is told so")
try:
    bbexclude.add({"skipFirstCharThenStartsWith": ":\\Media\\"}); ok(False, "a rule cannot be added before the client wrote the file")
except ValueError as exc:
    ok("first backup pass" in str(exc), "a rule cannot be added before the client wrote the file: %s" % exc)
with open(bbexclude.FILE, "w") as fh:
    fh.write(_CLIENT_XML)
_x = bbexclude.add({"skipFirstCharThenStartsWith": "D:\\Media\\", "hasFileExtension": ".iso"})
ok(_x["rules"] == [{"skipFirstCharThenStartsWith": ":\\Media\\", "contains_1": "*", "contains_2": "*",
                    "doesNotContain": "*", "endsWith": "*", "hasFileExtension": "iso", "index": 0}] and _x["other"] == 1,
   "a drive letter is dropped and a leading dot on the extension too; the client's rule is counted, not touched: %r" % _x["rules"])
_txt = open(bbexclude.FILE).read()
ok(_txt.startswith(_CLIENT_XML.replace("</bzexclusions>\n", "")) and _txt.endswith("</bzexclusions>\n")
   and bbexclude.BEGIN in _txt and _txt.count("<excludefname_rule") == 2,
   "the client's text is kept byte for byte and the managed block sits inside the closing tag")
ok('skipFirstCharThenStartsWith=":\\Media\\" contains_1="*" contains_2="*" doesNotContain="*" endsWith="*" hasFileExtension="iso" />' in _txt
   and 'plat="win" osVers="*" ruleIsOptional="t"' in _txt, "the rule is written in the client's own form")
ok(os.path.exists(bbexclude.FILE + ".bb64-bak"), "the previous file is kept beside it")
_x = bbexclude.add({"skipFirstCharThenStartsWith": "cache", "contains_1": "a&b <c>"})
ok(_x["rules"][1]["skipFirstCharThenStartsWith"] == ":\\cache" and _x["rules"][1]["contains_1"] == "a&b <c>"
   and 'contains_1="a&amp;b &lt;c&gt;"' in open(bbexclude.FILE).read(),
   "a bare folder gets the drive prefix and attribute values are escaped on the way out and back")
_x = bbexclude.update(0, {"skipFirstCharThenStartsWith": ":\\Media\\", "endsWith": "\\thumbs.db"})
ok(_x["rules"][0]["endsWith"] == "\\thumbs.db" and _x["rules"][0]["hasFileExtension"] == "*" and len(_x["rules"]) == 2,
   "an update replaces the rule at that index")
_x = bbexclude.delete(0)
ok(len(_x["rules"]) == 1 and _x["rules"][0]["skipFirstCharThenStartsWith"] == ":\\cache" and _x["rules"][0]["index"] == 0,
   "a delete renumbers what is left")
ok(bbexclude.load()["other"] == 1 and open(bbexclude.FILE).read().count("cookies") == 1,
   "through all of that the client's rule is still there, once")
for bad, why in (({}, "every criterion"), ({"skipFirstCharThenStartsWith": "a"}, "four characters"),
                 ({"hasFileExtension": "a b"}, "no spaces"), ({"endsWith": 'x"y'}, "quote"),
                 ({"contains_1": 5}, "text")):
    try:
        bbexclude.normalise(bad); ok(False, "refused: %r" % bad)
    except ValueError as exc:
        ok(why in str(exc), "refused: %r (%s)" % (bad, exc))
try:
    bbexclude.delete(7); ok(False, "a delete past the end is refused")
except ValueError:
    ok(True, "a delete past the end is refused")
_point(_src); _point_recover(_src)
with open(bbexclude.FILE, "w") as fh:
    fh.write(_CLIENT_XML)
bbexclude.add({"skipFirstCharThenStartsWith": ":\\Media\\", "hasFileExtension": "iso"})
ok(bbrecover.load() is None and bbrecover.state()["source"] == "variable", "with no stored switch the variable decides")
bbrecover.save(True)
ok(bbrecover.load() == {"enabled": True} and bbrecover.state()["source"] == "setting" and bbrecover.state()["enabled"],
   "a stored switch wins over the variable")
ok(open(bbrecover.STORE).read().strip() == '{"enabled": true}', "the store is one line of JSON a shell can grep")
bbrecover.clear()
ok(bbrecover.load() is None, "clearing hands the decision back to the variable")
bbrecover.save(False)

# ---- datasets as folders: the Settings store and what the page is shown --------------------
os.environ.pop("MOUNTPOINTS_AS_DIRS", None)
_dd = bbmounts.DOSDEVICES
os.makedirs(_dd)
for _l, _sub in (("m", ["share1", "share2", "plain"]), ("n", ["media"])):
    for _x in _sub:
        os.makedirs(os.path.join(_src, "drive_" + _l, _x))
    os.symlink(os.path.join(_src, "drive_" + _l), "%s/%s:" % (_dd, _l))
os.symlink("/", _dd + "/z:")
ok(bbmounts.load() is None and bbmounts.effective() == ("", "variable"), "with no store and no variable, no drive is included")
ok(not bbmounts.available() and not bbmounts.state()["available"], "WineHQ's Wine (no manifest) has no datasets-as-folders patch")
os.environ["MOUNTPOINTS_AS_DIRS"] = "all"
ok(bbmounts.effective() == ("1", "variable"), "MOUNTPOINTS_AS_DIRS=all is every drive")
for _v in ("", "all", "on", "On ", "enabled", "yes", "1", "off", "OFF", "disabled", "no", "0", "none", "d", "de", "ed",
           "E:, d:,e", "a,c,z", "d e", "d;e", "n o", "enable", "every", "never", "d/e", "*", "2", "d,,e", ",",
           '"d,e"', "'all'", '" off "'):
    _sh = subprocess.run(["sh", "-c", '. "$1"; bb_mountpoints_value', "_", os.path.join(BETA, "lib", "bb-mountpoints.sh")],
                         env=dict(os.environ, BB_MOUNTPOINTS_STORE=bbmounts.STORE, MOUNTPOINTS_AS_DIRS=_v),
                         capture_output=True, text=True).stdout
    ok(bbmounts.from_variable(_v) == _sh, "MOUNTPOINTS_AS_DIRS=%r is %r on the page and at start-up: %r" % (_v, bbmounts.from_variable(_v), _sh))
ok([bbmounts.from_variable(_v) for _v in ("on", "off", "every", "d,e")] == ["1", "", "", "de"],
   "on is every drive, off is none, and a word is not read as drive letters")
os.environ["MOUNTPOINTS_AS_DIRS"] = "N:, m"
ok(bbmounts.effective() == ("mn", "variable"), "the variable's letters are normalised")
_st = bbmounts.state()
ok([d["letter"] for d in _st["drives"]] == ["M", "N"] and all(d["enabled"] for d in _st["drives"]),
   "the page lists the mapped drives and leaves out Wine's z: -> /: %r" % _st["drives"])
ok(_st["drives"][0]["mounts"] == [] and _st["restart_needed"] is False and _st["applied"] is None,
   "plain folders are not counted as separate filesystems, and with nothing applied no restart is asked for")
ok(bbmounts.save("E:,d") == {"drives": "de"} and bbmounts.effective() == ("de", "setting"), "a stored choice wins over the variable")
ok(open(bbmounts.STORE).read().strip() == '{"drives": "de"}', "the store is one line of JSON a shell can read")
_mp_sh = subprocess.run(["sh", "-c", '. "$1"; bb_mountpoints_value', "_",
                         os.path.join(BETA, "lib", "bb-mountpoints.sh")],
                        env=dict(os.environ, BB_MOUNTPOINTS_STORE=bbmounts.STORE, MOUNTPOINTS_AS_DIRS="all"),
                        capture_output=True, text=True)
ok(_mp_sh.stdout == "de", "the shell helper startapp.sh uses reads the same store the same way: %r" % _mp_sh.stdout)
with open(bbmounts.APPLIED, "w") as fh:
    fh.write("m\n")
ok(bbmounts.state()["restart_needed"] is True, "a choice that differs from what Wine was started with asks for a restart")
for _bad in ("d; rm -rf /", 5, "d/e"):
    try:
        bbmounts.save(_bad); ok(False, "refused: %r" % (_bad,))
    except ValueError:
        ok(True, "refused: %r" % (_bad,))
ok(bbmounts.save("") == {"drives": ""} and bbmounts.effective() == ("", "setting"), "an empty choice is stored as no drives")
bbmounts.clear()
ok(bbmounts.load() is None and bbmounts.effective() == ("mn", "variable"), "clearing hands the decision back to the variable")
os.environ.pop("MOUNTPOINTS_AS_DIRS", None)
bbmounts.save("m")

# ---- Wine patch switches: the Settings store, the interlocks, what the page is shown ------
_WS = ("WINE_SOCK_SEND_READY", "WINE_SOCK_FDWRITE_REARM", "WINE_SERVICE_TOKEN", "WINE_OFD_LOCKS", "WINE_CASE_CACHE",
       "WINE_HEAP_LFH_REUSE", "WINE_SKIP_ANON_STATFS")
for _v in _WS + ("BACKBLAZE_VERSION",):
    os.environ.pop(_v, None)
ok(bbwine.state()["wine"] == "winehq", "with no manifest the page says the image runs WineHQ's Wine")
try:
    bbwine.save({"WINE_CASE_CACHE": True}); ok(False, "a switch cannot be saved for WineHQ's Wine")
except ValueError as exc:
    ok("no Case-sensitivity cache switch" in str(exc), "a switch cannot be saved for WineHQ's Wine: %s" % exc)
with open(bbwine.MANIFEST, "w") as fh:
    fh.write("wine_ref wine-11.19\n" + "".join("applied %s switch\n" % p for p in
             ("wine-writability-fix", "wine-fdwrite-rearm", "wine-token-localsystem",
              "wine-debug-privilege-bypass", "wine-ofd-locks", "wine-case-cache")) +
             "applied wine-mountpoint-dirs builtin\n" + "applied wine-heap-lfh-reuse switch\n" +
             "applied wine-anon-device-removable switch\n")
ok(bbmounts.available(), "a Wine whose manifest has the patch offers datasets as folders")
for _v in _WS:
    os.environ[_v] = "1"
_ws = bbwine.state()
ok(_ws["wine"] == "patched" and _ws["wine_ref"] == "wine-11.19", "the manifest names the Wine")
ok([x["class"] for x in _ws["switches"]] == ["fix", "performance", "fix", "fix", "performance", "fix", "performance",
                                         "experimental"],
   "every switch has its class for the lozenge: %r" % [x["class"] for x in _ws["switches"]])
ok(all(x["value"] and x["source"] == "variable" for x in _ws["switches"] if not x["drives"]),
   "with the beta's variables every switch is on, following the variables")
ok([x for x in _ws["switches"] if x["drives"]][0].get("value") is None, "datasets as folders is listed but set per drive")
try:
    bbwine.save({"WINE_SOCK_SEND_READY": False, "WINE_SOCK_FDWRITE_REARM": True}); ok(False, "the re-arm without the fix is refused")
except ValueError as exc:
    ok("needs Upload writability fix" in str(exc), "the re-arm without the writability fix is refused: %s" % exc)
os.environ["BACKBLAZE_VERSION"] = "10.0.3.1075"
try:
    bbwine.save({"WINE_SERVICE_TOKEN": False}); ok(False, "the token off under a pin that needs it is refused")
except ValueError as exc:
    ok("needs the service token" in str(exc), "the token off under a pin that needs it is refused: %s" % exc)
os.environ["BACKBLAZE_VERSION"] = ""
for _bad in ({"WINE_NOPE": True}, {"WINE_MOUNTPOINTS_AS_DIRS": True}, {"WINE_CASE_CACHE": "yes"}, ["x"]):
    try:
        bbwine.save(_bad); ok(False, "refused: %r" % (_bad,))
    except ValueError:
        ok(True, "refused: %r" % (_bad,))
ok(bbwine.save({"WINE_SERVICE_TOKEN": False, "WINE_CASE_CACHE": False}) == {"WINE_CASE_CACHE": "0", "WINE_SERVICE_TOKEN": "0"},
   "the token off with no pin is allowed")
with open(bbwine.CLIENT_VERSION, "w") as fh:
    fh.write("10.0.3.1075\n")
_ws = bbwine.state()
ok(_ws["stored"] and _ws["client"]["token_off_pins"] and _ws["client"]["installed"] == "10.0.3.1075",
   "and the page is told the client will be pinned over the installed one")
_tok = [x for x in _ws["switches"] if x["var"] == "WINE_SERVICE_TOKEN"][0]
ok(_tok["value"] is False and _tok["source"] == "setting", "a stored switch wins over the variable")
_ws_sh = subprocess.run(["sh", "-c", '. "$1"; bb_ws_resolve', "_", os.path.join(HERE, "..", "rootfs", "usr", "local", "lib", "bb-wine-switches.sh")],
                        env=dict(os.environ, BB_WS_REGISTRY=bbwine.REGISTRY, BB_WS_MANIFEST=bbwine.MANIFEST, BB_WS_STORE=bbwine.STORE),
                        capture_output=True, text=True).stdout.split("\n")
ok("WINE_SERVICE_TOKEN 0 " in _ws_sh and "WINE_CASE_CACHE 0 " in _ws_sh and "WINE_OFD_LOCKS 1 " in _ws_sh,
   "the shell helper startapp.sh uses reads the same store the same way: %r" % _ws_sh)
with open(bbwine.APPLIED, "w") as fh:
    fh.write("".join("%s=1\n" % v for v in _WS))
ok(bbwine.state()["restart_needed"], "a choice that differs from what Wine was started with asks for a restart")
bbwine.clear()
ok(bbwine.load() == {} and not bbwine.state()["restart_needed"], "clearing hands the decision back to the variables")
bbwine.save({"WINE_CASE_CACHE": False})
ok(bbdoctor.load() == {"read_depth": 3, "read_until_found": False}, "bb-doctor settings default to three levels, stop there")
bbdoctor.save({"read_depth": 7, "read_until_found": True})
ok(bbdoctor.load() == {"read_depth": 7, "read_until_found": True}, "and store what the page sets")
try:
    bbdoctor.save({"read_depth": 0}); ok(False, "a depth of zero is refused")
except ValueError:
    ok(True, "a depth of zero is refused")
_rec, _secret = bbapi.create("laptop", ["read"])
bbapi.set_enabled(False)
bbnotify.save({"endpoints": [{"kind": "ntfy", "label": "phone", "url": "https://example.invalid/topic",
                              "auth": "bearer", "token": "tok-123", "user": "", "template": ""},
                             {"kind": "custom", "label": "pager", "url": "https://example.invalid/send",
                              "auth": "none", "token": "", "user": "",
                              "template": '{"token": "app-key-1", "message": "{message}"}'}],
               "events": {"frozen": False, "milestone": True}, "skipped_threshold": 7})
bbquiet.save({"enabled": True, "windows": [{"days": [0, 4], "start": "22:00", "end": "07:00"}]})
bbdismiss.dismiss("licence", "Backblaze reports the licence as trial_expired")
bbdismiss.set_hidden(["stale"])
_cached_before = bbconfig.cached
bbconfig.cached = lambda: {"settings": {"num_backup_threads": "6", "net_auto_throttle": True}}
_avail_before = bbconfig.available
bbconfig.available = lambda: True
try:
    _plain = bbsettings.export()
    _sealed = bbsettings.export("hunter2", build="beta+1")
finally:
    bbconfig.cached = _cached_before
ok(_plain["format"] == "bb64-settings" and _plain["version"] == bbsettings.VERSION, "the file names its format and version")
ok(_plain["omitted"] == ["api_keys", "notifications"] and "secrets" not in _plain,
   "without a passphrase the secrets are left out and named")
ok(_plain["sections"]["notifications"]["endpoints"][0]["url"] == "" and
   _plain["sections"]["notifications"]["endpoints"][0]["token"] == "",
   "and the endpoints carry no URL or token")
ok("app-key-1" not in json.dumps(_plain) and _plain["sections"]["notifications"]["endpoints"][1]["label"] == "pager",
   "nor the body template, where some services take their key, though the label stays")
ok("tok-123" not in json.dumps(_sealed) and "example.invalid" not in json.dumps(_sealed)
   and _rec["id"] in json.dumps(bbapi._read()) and _rec["id"] not in json.dumps(_sealed["sections"]),
   "with a passphrase nothing secret is readable in the file")
ok(_sealed["sections"]["client"]["settings"] == {"num_backup_threads": "6", "net_auto_throttle": True},
   "the client's writable settings travel as values")

_point(_dst); _point_recover(_dst)
with open(bbexclude.FILE, "w") as fh:
    fh.write(_CLIENT_XML)
shutil.copy(_src + "/bb64-patches", bbwine.MANIFEST)    # the destination runs the same patched Wine
_written = []
_report = bbsettings.import_(json.loads(json.dumps(_sealed)), "hunter2",
                             write_client=lambda k, v: (_written.append((k, v)) or (True, "set")))
ok(sorted(_written) == [("net_auto_throttle", True), ("num_backup_threads", 6)],
   "client settings are written back through the validator: %r" % _written)
ok(bbapi._read()[0]["hash"] == _rec["hash"] and bbapi._read()[0]["label"] == "laptop" and not bbapi.enabled(),
   "the key record and the API switch are restored")
ok(bbapi.verify(_secret, "read") is not None,
   "the same key string authenticates against the restored record")
_n = bbnotify.load()
ok("app-key-1" in _n["endpoints"][1]["template"], "a passphrase brings the body template back whole")
ok(_n["endpoints"][0]["token"] == "tok-123" and _n["endpoints"][0]["url"] == "https://example.invalid/topic"
   and _n["events"]["frozen"] is False and _n["skipped_threshold"] == 7, "notification endpoints, events and threshold are restored")
ok(bbquiet.load() == {"enabled": True, "windows": [{"days": [0, 4], "start": "22:00", "end": "07:00"}]},
   "quiet hours are restored")
ok("licence" in bbdismiss.load()["keys"] and bbdismiss.hidden() == frozenset({"stale"}),
   "dismissed warnings and hidden kinds are restored")
ok(any(a.startswith("api_keys") for a in _report["applied"]) and "client: 2 written" in _report["applied"],
   "the report says what was applied: %r" % _report["applied"])
ok(_sealed["sections"]["recovery"] == {"watchdog": False} and bbrecover.load() == {"enabled": False},
   "the recovery switch travels and is restored")
ok(bbdoctor.load() == {"read_depth": 7, "read_until_found": True}, "bb-doctor's settings travel and are restored")
ok(_sealed["sections"]["mountpoints"] == {"drives": "m"} and bbmounts.load() == {"drives": "m"},
   "the datasets-as-folders choice travels and is restored")
ok(_sealed["sections"]["wine"] == {"switches": {"WINE_CASE_CACHE": False}} and bbwine.load() == {"WINE_CASE_CACHE": "0"},
   "the Wine switches travel and are restored")
ok(_sealed["sections"]["exclusions"] == {"rules": [{"skipFirstCharThenStartsWith": ":\\Media\\", "contains_1": "*", "contains_2": "*",
                                                      "doesNotContain": "*", "endsWith": "*", "hasFileExtension": "iso"}]}
   and [r["hasFileExtension"] for r in bbexclude.load()["rules"]] == ["iso"]
   and bbexclude.load()["other"] == 1 and "cookies" in open(bbexclude.FILE).read(),
   "the managed exclusion rules travel and are restored into the destination's own file, around the client's rules")
try:
    bbsettings.import_(json.loads(json.dumps(_sealed)), "wrong"); ok(False, "a wrong passphrase is refused")
except ValueError as exc:
    ok("passphrase" in str(exc), "a wrong passphrase is refused: %s" % exc)
try:
    bbsettings.import_(json.loads(json.dumps(_sealed))); ok(False, "an encrypted file without a passphrase is refused")
except ValueError as exc:
    ok("passphrase" in str(exc), "an encrypted file without a passphrase is refused")
# The file describes the whole endpoint, so a blank token in it is no token. It
# used to pick up whatever was stored here under the same id.
_blank = json.loads(json.dumps(_plain)); del _blank["omitted"]
del _blank["sections"]["notifications"]["endpoints"][1:]
_blank["sections"]["notifications"]["endpoints"][0]["url"] = "https://192.0.2.10/hook"
bbsettings.import_(_blank, sections=["notifications"])
ok([(e["url"], e["token"]) for e in bbnotify.load()["endpoints"]] == [("https://192.0.2.10/hook", "")],
   "an imported endpoint with no token does not take the one stored here")
_newer = dict(_plain, version=bbsettings.VERSION + 1)
try:
    bbsettings.import_(_newer); ok(False, "a newer file is refused")
except ValueError as exc:
    ok("update the container" in str(exc), "a newer file is refused with the reason")
try:
    bbsettings.import_({"format": "something-else", "version": 1}); ok(False, "another format is refused")
except ValueError as exc:
    ok("not a Backblaze 64 settings file" in str(exc), "another format is refused")
_r2 = bbsettings.import_(json.loads(json.dumps(_plain)), sections=["quiet_hours", "api_keys"])
ok(_r2["skipped"] == ["api_keys: not in the file (exported without a passphrase)"] and _r2["applied"] == ["quiet_hours"],
   "a passphrase-less file restores what it has and says what it lacks: %r" % _r2)
_bad = json.loads(json.dumps(_sealed)); _bad["sections"]["client"]["settings"]["num_backup_threads"] = "lots"
_before = bbquiet.load()
try:
    bbsettings.import_(_bad, "hunter2", write_client=lambda k, v: (True, "")); ok(False, "a bad value is refused")
except ValueError as exc:
    ok(bbquiet.load() == _before, "a bad value refuses the whole file before anything is written: %s" % exc)

# Every section is checked before the first write. Each file here is sound in the
# sections that come first and wrong in a later one.
def _stores():
    return (bbapi._read(), bbapi.enabled(), bbnotify.load(), bbquiet.load(), bbdismiss.load(), bbrecover.load(),
            bbdoctor.load(), bbexclude.load())


def _altered(change):
    doc = json.loads(json.dumps(_sealed))
    # Different from what is stored, so that a section written early shows.
    doc["sections"]["notifications"]["skipped_threshold"] = 42
    doc["sections"]["quiet_hours"] = {"enabled": False, "windows": [{"days": [1], "start": "01:00", "end": "02:00"}]}
    change(doc["sections"], doc)
    return doc


_before = _stores()
for _what, _change in (
        ("a read depth out of range", lambda s, d: s["doctor"].update(read_depth=99)),
        ("a malformed quiet window", lambda s, d: s["quiet_hours"].update(windows=[{"days": [9], "start": "x", "end": "y"}])),
        ("too many exclusion rules", lambda s, d: s["exclusions"].update(rules=s["exclusions"]["rules"] * 201)),
        ("warnings as a list", lambda s, d: s["warnings"].update(dismissed=["x"])),
        ("events as a list", lambda s, d: s["notifications"].update(events=["frozen"])),
        ("a thread count of Infinity", lambda s, d: s["client"]["settings"].update(num_backup_threads=float("inf"))),
        ("version 0", lambda s, d: d.update(version=0)),
        ("a negative version", lambda s, d: d.update(version=-1))):
    try:
        bbsettings.import_(_altered(_change), "hunter2", write_client=lambda k, v: (True, ""))
        _said = "accepted"
    except ValueError as exc:
        _said = "refused"
    except Exception as exc:
        _said = "%s: %s" % (type(exc).__name__, exc)
    ok(_said == "refused" and _stores() == _before, "%s refuses the file with every store as it was (%s)" % (_what, _said))
    for _n, _c in ((bbnotify, _before[2]), (bbquiet, _before[3])):
        _n.save(_c)
    bbapi._write(_before[0]); bbapi.set_enabled(_before[1])

# A disk that fills up can still stop it between two sections.
_real_write = bbdismiss._write
def _full(rec):
    raise OSError(28, "No space left on device")
bbdismiss._write = _full
try:
    bbsettings.import_(_altered(lambda s, d: None), "hunter2"); _exc = None
except Exception as exc:
    _exc = exc
finally:
    bbdismiss._write = _real_write
ok(isinstance(_exc, ValueError) and getattr(_exc, "applied", None) == ["notifications", "quiet_hours"]
   and "warnings" in str(_exc), "a write that fails says which sections were already in place: %r" % _exc)

# Each bzcli call is a Wine start, and the page waits for all of them.
_calls = []
_client = {"num_backup_threads": "6", "net_auto_throttle": True, "net_throttle": "10", "max_filesize_mb": "4000",
           "backup_on_battery": False, "numdays_warn_if_no_backup": "7", "online_hostname": "NAS",
           "allow_network_tests": True}
def _bzcli(args):
    _calls.append(args[0])
    if args[0] == "configure":
        k, v = args[-1].split("=", 1)
        _client[k] = v
    return True, json.dumps(_client) if args[-1] == "/settings" else "{}", ""
def _import_client(**changed):
    doc = {"format": "bb64-settings", "version": 1, "sections": {"client": {"settings": dict(_file, **changed)}}}
    _calls.clear()
    return bbsettings.import_(doc)["applied"], _calls.count("configure"), _calls.count("report")
_run_before, bbconfig._run = bbconfig._run, _bzcli
_file = dict(_client)
bbconfig.read(force=True)
_got = _import_client(num_backup_threads=9, online_hostname="Attic")
ok(_got == (["client: 2 written, 6 already set"], 2, len(bbconfig.PATHS)),
   "an import writes the settings that differ and reads them back once: %r" % (_got,))
ok(bbconfig.cached()["settings"]["num_backup_threads"] == "9", "and the reading in hand is the new one")
_client.update(num_backup_threads="3")      # in the client's own window, after the last reading
_got = _import_client(num_backup_threads=9, online_hostname="Attic")
ok(_client["num_backup_threads"] == "9" and _got[1] == 1,
   "a setting changed since the last reading is still put right: %r" % (_got,))
bbconfig._run = _run_before

# Bodies that are JSON and not what the route expects are answered, not dropped.
import http.client, http.server
_httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), bbweb.Handler)
threading.Thread(target=_httpd.serve_forever, daemon=True).start()
def _post(path, body, **headers):
    c = http.client.HTTPConnection("127.0.0.1", _httpd.server_port, timeout=10)
    try:
        c.request("POST", path, body, dict({"X-Requested-With": "bb64"}, **headers))
        r = c.getresponse()
        return r.status, json.loads(r.read() or b"{}")
    except http.client.HTTPException as exc:
        return type(exc).__name__, {}
    finally:
        c.close()
bbapi.set_enabled(True)
_, _key = bbapi.create("bodies", ["read", "configure", "diagnose"])
_bearer = {"Authorization": "Bearer " + _key}
_tools_here, bbweb.bbtools.available = bbweb.bbtools.available, lambda name: True
_err, sys.stderr = sys.stderr, io.StringIO()
try:
    _answers = [(p, b, _post(p, b, **h)) for p, b, h in (
        ("/manage/quiet", "[1]", {}), ("/manage/quiet", "null", {}), ("/manage/keys", '"x"', {}),
        ("/manage/keys", '{"label": 5}', {}), ("/manage/keys/revoke", '{"id": 5}', {}),
        ("/manage/keys", '{"label": "a", "scopes": ["read"], "expires_days": "inf"}', {}),
        ("/manage/notify", '{"events": [1]}', {}), ("/manage/doctor", '{"read_depth": Infinity}', {}),
        ("/manage/settings/import", '{"doc": {"format": "bb64-settings", "version": 0, "sections": {}}}', {}),
        ("/api/v1/client", "[]", _bearer), ("/api/v1/client", '{"key": "num_backup_threads", "value": Infinity}', _bearer),
        ("/api/v1/tools/doctor", "[]", _bearer))]
    bbdismiss._write = _full
    _stop = _post("/manage/settings/import", json.dumps({"doc": _altered(lambda s, d: None), "passphrase": "hunter2"}))
finally:
    bbdismiss._write = _real_write
    sys.stderr = _err
    bbweb.bbtools.available = _tools_here
    _httpd.shutdown(); _httpd.server_close()
for _p, _b, _a in _answers:
    ok(_a[0] == 400 and _a[1].get("error"), "POST %s %s is answered 400: %r" % (_p, _b[:60], _a))
ok(_stop[0] == 500 and _stop[1].get("applied") == ["notifications", "quiet_hours"],
   "an import that stopped partway answers with what it had applied: %r" % (_stop,))
bbconfig.available = _avail_before

# ---- the event stream -------------------------------------------------------------------
# Over a real socket, since the headers and the end of the connection are what
# is under test. nginx holds a response back until it is complete unless the
# response says otherwise, and this one never completes. And a stream outlives
# the check made when it was opened, so a key revoked since has to end it.
import http.client, http.server


class _QuietHandler(bbweb.Handler):
    def log_message(self, *a): pass


_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler); _srv.daemon_threads = True
threading.Thread(target=_srv.serve_forever, daemon=True).start()


def _bump():
    with bbweb._events_cv:
        bbweb._events_seq += 1
        bbweb._events_cv.notify_all()


def _stream(secret):
    c = http.client.HTTPConnection("127.0.0.1", _srv.server_address[1], timeout=5)
    c.request("GET", "/api/v1/events", headers={"Authorization": "Bearer " + secret})
    r = c.getresponse()
    r.readline(); r.readline()                       # the opening comment
    return c, r


def _ends(r):
    """True when the server closes the stream rather than sending more."""
    _bump()
    try:
        while True:
            line = r.readline()
            if not line:
                return True
            if line.startswith(b"data:"):
                _bump()
    except OSError:
        return False


bbapi.set_enabled(True)
_ev_rec, _ev_secret = bbapi.create("stream", ["read"])
_c, _r = _stream(_ev_secret)
ok(_r.status == 200 and _r.getheader("X-Accel-Buffering") == "no", "the event stream tells nginx not to hold it back")
ok(_r.readline() == b"event: state\n", "and its first message is the current state")
bbapi.revoke(_ev_rec["id"])
ok(_r.status == 200 and _ends(_r), "revoking the key ends a stream that is already open")
_c.close()
_ev_rec, _ev_secret = bbapi.create("stream again", ["read"])
_c, _r = _stream(_ev_secret)
bbapi.set_enabled(False)
ok(_r.status == 200 and _ends(_r), "and so does switching the API off")
bbapi.set_enabled(True); _c.close(); bbapi.revoke(_ev_rec["id"]); _srv.shutdown(); _srv.server_close()


# ---- faults on the monitor's pages --------------------------------------------------
_PAGES = ("KEYS_HTML", "SETTINGS_HTML", "STATUS_HTML", "TOOLS_HTML", "INDEX_HTML")
_shell = {n: open(os.path.join(BETA, "..", "..", "opt", "bb-shell", n), encoding="utf-8").read()
          for n in ("index.html", "starting.html")}
for _name, _page in [(n, getattr(bbweb, n)) for n in _PAGES] + sorted(_shell.items()):
    ok('<html lang="en-GB">' in _page, "%s says which language it is in" % _name)
ok(re.search(r'<ul id="timeline"[^>]* tabindex="0"[^>]* aria-label="', bbweb.STATUS_HTML),
   "the timeline, which scrolls, can be reached from the keyboard and has a name")
# Auto margins stop a flex item stretching, so it took the width of its longest line.
ok(re.search(r"\n  main\{[^}]*width:100%;[^}]*margin:0 auto", bbweb.INDEX_HTML),
   "the Monitor's main element takes the width of the screen, not of its contents")
ok(not re.search(r"\.stat\{[^}]*nowrap", bbweb.INDEX_HTML), "a reading wider than the screen wraps")


def _js(page, names, body):
    """What `body` returns in node, with the page's own functions in scope."""
    src = ""
    for name in names:
        m = re.search(r"^function %s\((?:[^\n]*\}$|.*?^\}$)" % name, page, re.S | re.M)
        src += m.group(0) + "\n"
    r = subprocess.run(["node", "-e", src + "console.log(JSON.stringify((function(){%s})()));" % body],
                       capture_output=True, text=True, timeout=60)
    return json.loads(r.stdout) if r.returncode == 0 else r.stderr


if shutil.which("node"):
    _boxes = _js(bbweb.SETTINGS_HTML, ["esc", "csControl"],
                 "return ['int', 'text'].map(function(t){ return csControl({type: t, label: 'Threads \"x\"', value: 4}); });")
    ok(all(' aria-label="Threads &quot;x&quot;"' in b for b in _boxes),
       "a number box and a text box for a client setting are labelled (%s)" % _boxes)
    _off = _js(bbweb.SETTINGS_HTML, ["quietStateText"],
               "return [{in_window: true, window_end: 1789000000}, {next_start: 1789000000}, {}].map(quietStateText);")
    ok(_off == ["Off."] * 3, "quiet hours that are switched off say so, whatever windows are kept (%r)" % _off)
    _on = _js(bbweb.SETTINGS_HTML, ["quietStateText"],
              "return [{enabled: true, in_window: true, window_end: 1789000000}, "
              "{enabled: true, next_start: 1789000000}, {enabled: true}].map(quietStateText);")
    ok(_on[0].startswith("In a window until ") and _on[1].startswith("Next window: ") and _on[2] == "No windows yet.",
       "quiet hours that are on still describe the window (%r)" % _on)
    _counts = _js(bbweb.INDEX_HTML, ["fmtCount"], "return [999, 75300, 999499, 999500, 999999, 1000000].map(fmtCount);")
    ok(_counts == ["999", "75k", "999k", "1.0M", "1.0M", "1.0M"],
       "a count just under a million is not printed as 1000k (%r)" % _counts)
    _states = _js(bbweb.INDEX_HTML, ["esc", "stateHtml"],
                  "return ['Producing file lists', 'Scanning', 'Preparing', 'Transmitting', 'Idle'].map("
                  "function(s){ return stateHtml({state: s}).match(/State: <span class=\"(\\w*)\"/)[1]; });")
    ok(_states == ["warn", "warn", "warn", "good", ""], "a scan takes the warning colour under the client's name for it (%r)" % _states)

    # The Copy button beside a new key, with no clipboard, one that refuses, and one that works.
    _click = re.search(r"document\.getElementById\('copy'\)\.addEventListener\('click', function\(\)\{\n(.*?)\n\}\);",
                       bbweb.KEYS_HTML, re.S).group(1)
    _copied = subprocess.run(["node", "-e", """
var click = new Function('navigator', 'document', 'prompt', 'setTimeout', %s);
var out = [];
function run(clip){
  var btn = {textContent: 'Copy'}, asked = null;
  click.call(btn, {clipboard: clip}, {getElementById: function(){ return {textContent: 'bb64_key'}; }},
             function(m, t){ asked = t; }, function(){});
  return new Promise(function(ok){ setTimeout(function(){ out.push([btn.textContent, asked]); ok(); }, 10); });
}
process.on('unhandledRejection', function(){});
run(undefined).then(function(){ return run({writeText: function(){ return Promise.reject(new Error('no')); }}); })
  .then(function(){ return run({writeText: function(){ return Promise.resolve(); }}); })
  .then(function(){ console.log(JSON.stringify(out)); });
""" % json.dumps(_click)], capture_output=True, text=True, timeout=60)
    ok(_copied.stdout.strip() == '[["Copy","bb64_key"],["Copy","bb64_key"],["Copied",null]]',
       "a new key's Copy button says Copied only when it was copied, and offers the key otherwise (%s)"
       % (_copied.stdout.strip() or _copied.stderr))
else:
    print("SKIP the pages' functions (node is not installed)")

# The terminal monitor colours the state by the same names.
_tm = open(os.path.join(BETA, "bin", "bb-monitor"), encoding="utf-8").read()
_scol = re.search(r"scol=(.+)", _tm).group(1)
ok([eval(_scol, {"GOOD": "good", "WARN": "warn", "NORM": "", "stt": s})
    for s in ("Producing file lists", "Scanning", "Preparing", "Transmitting", "Idle")]
   == ["warn", "warn", "warn", "good", ""], "the terminal monitor gives a scan the warning colour too")


def _mbit_str(rate):
    return bbweb.snapshot_to_json({
        "rate": rate, "mem": None, "swap": None, "files": [], "recent": [], "threads": 1, "state": "Idle",
        "chunks": 0, "sess": 0})["rate_mbit_str"]


ok([_mbit_str(r) for r in (0, 0.11, 1.18, 1.19, 11.9)]
   == ["~0.0 Mbit/s", "~0.9 Mbit/s", "~9.9 Mbit/s", "~10 Mbit/s", "~100 Mbit/s"],
   "a slow line's rate keeps a decimal (%r)" % [_mbit_str(r) for r in (0, 0.11, 1.18, 1.19, 11.9)])

for _api_in in (None, {"ok": False, "error": "warming up"}):
    _txt = bbweb.summary_text(_api_in)
    ok(_txt.startswith("Backblaze 64 %s: monitor not ready" % bbweb.BUILD_LABEL),
       "the summary names the build before there is a sample (%r)" % _txt)
_txt = bbweb.summary_text({"ok": True, "build": "x", "backup": {"pct": 1, "total_bytes": 10 ** 12, "eta_date": "1 Jan 2027"},
                           "eta_trend": {"direction": "improving", "delta_seconds": -int(1.9 * 86400)}})
ok("(2d better than yesterday)" in _txt, "the summary rounds the change in the estimate as the page does")

# Requests over a real socket, because what is tested is the connection.
import http.client, socket
from http.server import ThreadingHTTPServer

_srv = ThreadingHTTPServer(("127.0.0.1", 0), bbweb.Handler)
threading.Thread(target=_srv.serve_forever, daemon=True).start()
_keep = (bbweb._latest, bbweb.bbctl.run, bbweb.bbctl.available, bbweb.bbreport.available)
bbweb.bbctl.run = lambda name: (True, "done")
bbweb.bbctl.available = lambda: True
bbweb.bbreport.available = lambda: False
bbapi.set_enabled(True)
_, _all = bbapi.create("connection", ["read", "control", "report"])


def _two(path, headers, body=b'{"x":1}'):
    """The status of a POST and of a second request sent on the same connection."""
    c = http.client.HTTPConnection("127.0.0.1", _srv.server_address[1], timeout=10)
    try:
        c.request("POST", path, body, headers)
        r = c.getresponse()
        r.read()
        first, sock = r.status, c.sock
        c.request("GET", "/api/v1/key", headers={"Authorization": "Bearer " + _all})
        r = c.getresponse()
        r.read()
        return first, r.status, c.sock is sock and sock is not None
    except (OSError, http.client.HTTPException) as exc:
        return repr(exc)
    finally:
        c.close()


_bearer = {"Authorization": "Bearer " + _all}
for _path, _hdr, _want in (("/api/v1/control/pause", _bearer, 200), ("/api/v1/report", _bearer, 503),
                           ("/api/v1/control/pause", {}, 401), ("/api/v1/none", _bearer, 404),
                           ("/none", {}, 404), ("/manage/keys", {}, 403),
                           ("/manage/keys", {"X-Requested-With": "bb64"}, 400)):
    _got = _two(_path, _hdr)
    ok(_got == (_want, 200, True), "after a %d from %s the same connection takes another request (%r)" % (_want, _path, _got))


def _raw(head, body=b""):
    """Everything the service sends back, for a request it should hang up after."""
    with socket.create_connection(_srv.server_address, timeout=10) as s:
        s.sendall(head.encode() + b"\r\nHost: x\r\n\r\n" + body)
        out = b""
        try:
            while True:
                got = s.recv(65536)
                if not got:
                    return out
                out += got
        except OSError as exc:
            return out + repr(exc).encode()


for _head, _want in (("POST /none HTTP/1.1\r\nContent-Length: 9000000", 404),
                     ("POST /none HTTP/1.1\r\nTransfer-Encoding: chunked", 404),
                     ("POST /manage/keys HTTP/1.1\r\nX-Requested-With: bb64\r\nContent-Length: -1", 413),
                     ("POST /manage/keys HTTP/1.1\r\nX-Requested-With: bb64\r\nContent-Length: x", 400)):
    _got = _raw(_head)
    ok(_got.startswith(b"HTTP/1.1 %d " % _want) and _got.count(b"HTTP/1.1 ") == 1 and b"timed out" not in _got,
       "a body that is not read closes the connection after the %d (%s)" % (_want, _head.split("\r\n")[-1]))


def _ask(method, path, body=None):
    c = http.client.HTTPConnection("127.0.0.1", _srv.server_address[1], timeout=10)
    try:
        c.request(method, path, json.dumps(body) if body is not None else None, {"X-Requested-With": "bb64"})
        return json.loads(c.getresponse().read())
    finally:
        c.close()


# A dismissal shows in the next answer and does not wait for the next poll. The
# snapshot here is never rebuilt, so nothing but the request can bring it up to date.
bbdismiss.reset()
bbdismiss.set_hidden([])
_warn = {"dismissed": False, "hidden": False}
bbweb._latest = {
    "ok": True, "health": [dict(_warn, kind="skipped", key="skipped", text="3 files skipped", critical=False),
                           dict(_warn, kind="frozen", key="frozen", text="Safety freeze", critical=True)],
    "client": {"selection_notices": [dict(_warn, key="selection:%s:\\" % d, drive="%s:\\" % d, critical=False)
                                     for d in "DE"]}}
_before = json.dumps(bbweb._latest)
_ask("POST", "/manage/notices/dismiss", {"key": "skipped", "text": "3 files skipped"})
_ask("POST", "/manage/notices/dismiss", {"key": "selection:D:\\", "text": "D"})
bbdismiss.dismiss("frozen", "from before it was refused")
for _path in ("/manage/status", "/api/status"):
    _j = _ask("GET", _path)
    ok([h["dismissed"] for h in _j["health"]] == [True, False],
       "%s: a dismissed warning is marked at once, and a critical one never is" % _path)
    ok([n["dismissed"] for n in _j["client"]["selection_notices"]] == [True, False],
       "%s: so is a dismissed drive, and only that one" % _path)
bbdismiss.set_hidden(["selection"])
ok(all(n["dismissed"] and n["hidden"] for n in _ask("GET", "/manage/status")["client"]["selection_notices"]),
   "a kind that is switched off is off for every drive at once")
bbdismiss.set_hidden([])
bbdismiss.reset()
ok(not any(h["dismissed"] for h in _ask("GET", "/manage/status")["health"]), "and a reset brings them back at once")
ok(json.dumps(bbweb._latest) == _before, "the snapshot itself is left as it was")
bbweb._latest = {"ok": False, "error": "warming up"}
ok(_ask("GET", "/api/status") == bbweb._latest and _ask("GET", "/manage/status")["health"] == [],
   "a snapshot with no warnings in it is served as it is")
bbweb._latest, bbweb.bbctl.run, bbweb.bbctl.available, bbweb.bbreport.available = _keep
_srv.shutdown()
_srv.server_close()

# ---- /api/v1 as a consumer sees it, against openapi.json ----------------------------
# A client is generated from openapi.json, so what the server sends is checked
# against it over HTTP: every field documented with the right type, every status
# code declared, and no body where none is declared. The payload is built by the
# real readers from fixture files, so a field added to one of them and not to
# the document fails here.
import http.client, inspect
import bbctl, bbreport, bbtools

_DOC = os.path.join(BETA, "share", "bb-monitor", "openapi.json")
ok(open(_DOC, "rb").read() == open(os.path.join(HERE, "..", "docs", "openapi.json"), "rb").read(),
   "docs/openapi.json and the copy in the image are the same file")
with open(_DOC, encoding="utf-8") as fh:
    _spec31 = json.load(fh)
_TYPES = {"object": dict, "array": list, "string": str, "integer": int, "number": (int, float),
          "boolean": bool, "null": type(None)}


def _deref(node):
    while "$ref" in node:
        ref, node = node["$ref"], _spec31
        for part in ref.lstrip("#/").split("/"):
            node = node[part]
    return node


def _is(value, name):
    if isinstance(value, bool):
        return name == "boolean"
    return isinstance(value, _TYPES[name])


def _against(value, schema, at="$"):
    """What in value the schema does not allow, as a list. Stricter than JSON
    Schema: a field that is not documented is an error too."""
    schema = _deref(schema)
    if "oneOf" in schema:
        tries = [_against(value, s, at) for s in schema["oneOf"]]
        return [] if [] in tries else max(tries, key=lambda t: "is not one of" not in t[0])
    want = schema.get("type")
    if want is None:
        return []
    want = [want] if isinstance(want, str) else want
    if not any(_is(value, w) for w in want):
        return ["%s is not one of %s: %r" % (at, want, value)]
    if "enum" in schema and value not in schema["enum"]:
        return ["%s is not in the enum: %r" % (at, value)]
    out = []
    if isinstance(value, dict):
        props, extra = schema.get("properties", {}), schema.get("additionalProperties")
        for k, v in value.items():
            if k in props:
                out += _against(v, props[k], at + "." + k)
            elif not extra:
                out.append("%s.%s is not documented" % (at, k))
            elif isinstance(extra, dict):
                out += _against(v, extra, at + "." + k)
    elif isinstance(value, list) and "items" in schema:
        for i, v in enumerate(value):
            out += _against(v, schema["items"], "%s[%d]" % (at, i))
    return out


_now_s = int(time.time())
_vol_xml = '<bzvolume bzVolumeGuid="%s" %s />'
_api_files = {
    bbdata.BZSTAT_TOTAL: 'totnumbytesforbackup="4000000000000" totnumfilesforbackup="1000"'
        + "".join(_vol_xml % (g, 'pervol_sel_for_backup_numbytes="100"' + n)
                  for g, n in (("vD", ' pervol_sel_for_backup_numfiles="10"'), ("vE", ""))),
    bbdata.BZSTAT_REMAIN: 'remainingnumbytesforbackup="1000000000001" remainingnumfilesforbackup="300"'
        + _vol_xml % ("vD", 'pervol_remaining_files_numbytes="40" pervol_remaining_files_numfiles="4"'),
    bbdata.RPTS + "/bzstat_firstbackupfirstfileuploadedmillis.txt": str((_now_s - 100000) * 1000),
    bbdata.RPTS + "/bzstat_lastbackupcompleted.xml": 'gmt_millis="%d"' % ((_now_s - 100000) * 1000),
    bbdata.RPTS + "/bzstat_upload_success.xml": '<one_upload_success_stat day="20261001" num_upload_success="9" '
                                                'num_upload_fail_CvtTooBusy="2" />',
    bbdata.RPTS + "/bzstat_compress_save.xml": 'num_bytes_saved="5"',
    bbdata.PERFXML: 'perf_in_kbits_per_sec_larger_1mb="900" perf_in_kbits_per_sec_smaller_1mb="90"',
    bbdata.FLISTS + "/filestats.xml": 'everythingnum="10" everythingtotbytes="100" pictnum="4" ahguidcreated="20260101"',
    bbdata.FLISTS + "/topdirs.xml.future": 'numtopdirs="28" next_to_index="14"',
    bbdata.FLISTS + "/filestats.xml.future": 'everythingnum="10" everythingtotbytes="100"',
    bbdata.PAUSEINFO: '<x pauseuntil_gmt_millis="%d" pauseuntil_reason="ca_down_but_network_alive" />' % ((_now_s + 900) * 1000),
    bbdata.RECOVERY_LOG: "%d\twatchdog\trecovered: stopped the pass\n" % (_now_s - 60),
    bbdata.MILESTONES_MARK: json.dumps({"pct25": _now_s - 60}),
    bbdata.PROGRESS_HIST: json.dumps({"20261001": 10, "20261002": 10.5}),
    bbdata.ETA_HIST: json.dumps({"20200101": [1577836800, 9000000]}),
    bbdata.DONE_MARK: "done_at=%d days=3 bytes=4" % (_now_s - 60),
    bbdata.OVERVIEW: "",
}
_client_raw = {
    "/backup/license": {"status": "expires_20261004001046", "type": "personal", "renewal_failure": "card_declined",
                        "renewal_fail": {"gmt_time": "20261001000000"}},
    "/backup/installation": {"has_pek": False, "version": "10.0.3.1075"},
    "/backup/datacenter": {"cluster": "004", "url": "https://ca004.backblaze.com"},
    "/backup/status": {"safety_freeze": "frozen", "summary": "Backing up", "bztransmit": "running"},
    "/settings": {"num_backup_threads": 4, "backup_schedule_type": "continuously",
                  "bzdirfilter_add": [{"dir": "d:\\", "whichfiles": "all"}, {"dir": "e:\\", "whichfiles": "none"}]},
}
_SKIPPED_ROW = "2026-10-01\tcannot_read\tD:\\Jane\\payslip.pdf\n"


def _full_payload():
    bt = bbdata.backup_totals()
    # The estimate gather() works out: bytes over a measured rate, so a float.
    bt.update(eta_seconds=(bt["total"] - bt["done"]) / 700001.0, eta_samples=9)
    act = bbdata.activity()
    pause = dict(bbdata.pause_state(), draining=False)
    d = {"state": "Transmitting", "setup": {"signed_in": False, "stage": "sign_in"}, "backup": bt, "threads": 4, "rate": 1.5, "sess": 7, "chunks": 2,
         "mem": (1, 2, 50.0, 3), "swap": (1, 2, 50.0), "memory_by_process": [{"name": "bzfilelist", "rss_bytes": 1}],
         "scan": bbdata.scan_progress(True), "activity": act, "pause": pause, "pause_label": bbdata.pause_label(pause),
         "inherit": bbdata.inherit(text='inherit_stage="tbs_downloading" prog_out_of_thousand="305" '
                                        'tot_num_bytes_in_ibs_file="9" gmt_millis_this_file_written="1700000000000"',
                                   file_mtime=1, log_mtime=1),
         "health": [(k, "text") for k, _, _, _, _ in bbweb.WARNING_KINDS if k not in ("selection", "licence", "renewal")],
         "skipped": bbdata.skipped_files(), "skipped_list": bbdata.skipped_list(),
         "last_backup_days": bbdata.last_backup_days(), "first_backup": bbdata.first_backup(bt),
         "latency_ms": 12.5, "latency_host": "pod.example", "latency_note": None, "upload_pod": "pod.example",
         "compress_saved": bbdata.compress_saved(), "perf": bbdata.measured_perf(),
         "upload_success": bbdata.upload_success_today(), "upload_history": bbdata.upload_history(),
         "completion": bbdata.completion(bt), "milestones": bbdata.milestones(bt),
         "progress_history": bbdata.progress_history(record=False), "composition": bbdata.composition(),
         "uploaded": {"days": [{"day": "20261001", "bytes": None, "partial": False}, {"day": "20261002", "bytes": 5, "partial": True}],
                      "today_bytes": 5, "yesterday_bytes": 0, "total_bytes": 5, "average_bytes": 0, "average_days": 1,
                      "last_at": _now_s, "catching_up": False},
         "per_volume": bbdata.per_volume(), "remaining_shape": bbdata.remaining_shape(bt),
         "backing_up_since": bbdata.backing_up_since(), "eta_trend": bbdata._eta_trend(bt),
         "files": [("film.mkv", 10485760, 99999999, 12.34, (2, 10)), ("a.txt", 5, 0, 1, None)],
         "recent": [{"id": 1, "name": "film.mkv", "t": "10:00:00", "chunked": True, "done": 3, "total": 3, "bytes": 9, "first": 1, "last": 4},
                    {"id": 2, "name": "a.txt", "t": "10:00:00", "chunked": False, "small": True, "dedup": True},
                    {"id": 3, "name": "b.jpg", "t": "10:00:00", "chunked": False, "thr": 1, "bytes": 9, "secs": 2, "kbit": 36}],
         "chunkmap": {"file": "film.mkv", "total": 10, "sent": [0, 1], "inflight": [2]}}
    return bbweb.api_v1_payload(d)


_kept = [(bbdata, n, getattr(bbdata, n)) for n in ("read", "RPTS", "_mtime", "ETA_HIST", "MILESTONES_MARK", "client_state")] \
    + [(bbconfig, n, getattr(bbconfig, n)) for n in ("available", "_cache", "write", "health")] \
    + [(bbctl, n, getattr(bbctl, n)) for n in ("available", "run")] \
    + [(bbreport, n, getattr(bbreport, n)) for n in ("available", "start", "status")] \
    + [(bbtools, n, getattr(bbtools, n)) for n in ("available", "start", "status")] \
    + [(bbweb, n, getattr(bbweb, n)) for n in ("_latest_api", "CORS_ORIGINS")]
_server = bbweb.ThreadingHTTPServer(("127.0.0.1", 0), bbweb.Handler)
_server.daemon_threads = True
threading.Thread(target=_server.serve_forever, daemon=True).start()
_saved_keys = bbapi._read()


def _call(path, key=None, method="GET", body=None, origin=None, length=None):
    conn = http.client.HTTPConnection("127.0.0.1", _server.server_address[1], timeout=10)
    headers = {"Connection": "close"}
    if key:
        headers["Authorization"] = "Bearer " + key
    if origin:
        headers["Origin"] = origin
    if length:
        headers["Content-Length"] = str(length)
    try:
        conn.request(method, "/api/v1" + path, body, headers)
        r = conn.getresponse()
        return r.status, r.headers, r.read()
    finally:
        conn.close()


def _documented(route, code, key, msg, path=None, method="GET", body=None, length=None):
    """Make the request, and hold the answer to what the document says of it."""
    status, headers, raw = _call(path or route, key, method, body, length=length)
    said = _spec31["paths"][route][method.lower()]["responses"].get(str(status))
    if status != code:
        wrong = ["answered %d" % status]
    elif said is None:
        wrong = ["%d is not declared" % status]
    elif not raw:
        wrong = ["a body is declared and none is sent"] if "content" in _deref(said) else []
    elif "application/json" not in _deref(said).get("content", {}):
        wrong = ["a body is sent and none is declared"]
    else:
        wrong = _against(json.loads(raw), _deref(said)["content"]["application/json"]["schema"])
    ok(not wrong, "%s %s, %s: %s" % (method, route, msg, "; ".join(wrong[:12]) or "as documented"))
    return json.loads(raw) if raw else {}


try:
    # The skipped-files report is read from disk through a cache keyed on its
    # stamp, so it is a real file and the rest are answered from the table.
    _rpts, bbdata.RPTS = bbdata.RPTS, os.path.join(FIX, "rpts")
    _api_files[bbdata.RPTS + bbdata.SKIPPED] = _SKIPPED_ROW * 2
    os.makedirs(bbdata.RPTS, exist_ok=True)
    with open(bbdata.RPTS + bbdata.SKIPPED, "w") as fh:
        fh.write("# SkippedFilesReportStarted\n" + _SKIPPED_ROW * 2)
    # The two histories are written as well as read, so they move too.
    for _n in ("ETA_HIST", "MILESTONES_MARK"):
        _was = getattr(bbdata, _n)
        setattr(bbdata, _n, os.path.join(FIX, os.path.basename(_was)))
        _api_files[getattr(bbdata, _n)] = _api_files.pop(_was)
    bbdata.read = lambda path: _api_files.get(path, _api_files.get(path.replace(bbdata.RPTS, _rpts), ""))
    bbdata._mtime = lambda path: time.time()
    bbdata.client_state = lambda: ("Transmitting", "D:\\film.mkv")
    bbconfig._cache = {"at": time.time(), "error": None, "started": 0,
                       "data": dict(bbconfig._shape(_client_raw), ok=True, at=_now_s, error=None)}
    bbapi.set_enabled(True)
    _, _all = bbapi.create("everything", list(bbapi.ORDER))
    _, _plain_read = bbapi.create("no names", ["read"])
    _full = _full_payload()
    bbweb._latest_api = _full

    _got = _documented("/status", 200, _all, "with everything set")
    _props = _spec31["components"]["schemas"]["Status"]["properties"]
    ok(set(_props) - {"error"} <= set(_got), "every documented status field is sent: missing %r"
       % sorted(set(_props) - {"error"} - set(_got)))
    _empty = sorted(k for k, v in _got.items() if v in (None, [], {}))
    ok(not _empty, "and the fixture sets every one of them, so each was compared: %r" % _empty)
    _documented("/status", 200, _plain_read, "without read:files")
    bbweb._latest_api = bbweb.api_v1_payload({"pause": {"paused": False, "until": None, "reason": None, "draining": False}, "state": "Idle",
                                              "threads": 0, "sess": 0, "chunks": 0})
    _documented("/status", 200, _all, "before the client has reported anything")
    bbweb._latest_api = {"schema": bbapi.SCHEMA, "ok": False, "error": "warming up"}
    _documented("/status", 200, _all, "before the first snapshot")
    _documented("/status", 200, _plain_read, "before the first snapshot, without read:files")
    bbweb._latest_api = _full

    # Every kind of health warning reaches the document, the guide and the gauges.
    _kinds = {k for k, _, _, _, _ in bbweb.WARNING_KINDS} - {"selection"}
    _raised = set(re.findall(r'out\.append\(\("(\w+)"', inspect.getsource(bbdata.health) + inspect.getsource(bbconfig.health)))
    ok(_raised == _kinds, "every kind that is raised is in WARNING_KINDS: %r" % sorted(_raised ^ _kinds))
    _enum = _deref(_spec31["components"]["schemas"]["Health"]["items"])["properties"]["kind"]["enum"]
    ok(set(_enum) == _kinds, "openapi.json lists every kind the health list can hold: %r" % sorted(set(_enum) ^ _kinds))
    with open(os.path.join(HERE, "..", "docs", "api-v1.md"), encoding="utf-8") as fh:
        _guide = fh.read()
    _section = _guide.split("### `health`\n")[1].split("\n### ")[0]
    _listed = set(re.findall(r"^\| `(\w+)` \| ", _section.split("Raised when")[-1], re.M))
    ok(_listed == _kinds, "and api-v1.md does: %r" % sorted(_listed ^ _kinds))
    ok(not [k for k in _props if "`%s`" % k not in _guide], "api-v1.md names every status field: missing %r"
       % [k for k in _props if "`%s`" % k not in _guide])
    _text = _call("/metrics", _all)[2].decode()
    for _g in ("health_warning", "health_dismissed"):
        _in = set(re.findall(r'^bb64_%s\{kind="(\w+)"\}' % _g, _text, re.M))
        ok(_in == _kinds, "bb64_%s has a sample for each: %r" % (_g, sorted(_in ^ _kinds)))
    ok('bb64_health_warning{kind="scanstop"} 1' in _text, "a stopped scan reads 1 on the alerting gauge")
    # The text format: one HELP and one TYPE per name, ahead of its samples,
    # with the samples of one name together.
    _heads = re.findall(r"^# (HELP|TYPE) (\S+)", _text, re.M)
    ok(len(_heads) == len(set(_heads)), "no metric declares its HELP or TYPE twice (%d lines, %d different)"
       % (len(_heads), len(set(_heads))))
    _runs = [n for n, _ in itertools.groupby(re.findall(r"^(?:# (?:HELP|TYPE) )?(bb64_\w+)", _text, re.M))]
    ok(len(_runs) == len(set(_runs)), "the lines of one metric are together")

    # ?fields= the ways an HTTP library writes it.
    for _q in ("state,paused", "state%2Cpaused", "state,%20paused", "state,+paused", "fields=state&fields=paused"):
        _r = json.loads(_call("/status?" + (_q if "=" in _q else "fields=" + _q), _all)[2])
        ok(set(_r) == {"schema", "ok", "state", "paused"}, "?%s returns both fields: %r" % (_q, sorted(_r)))
    ok(set(json.loads(_call("/status?fields=", _all)[2])) == set(_full), "an empty list still returns everything")

    # The other routes that answer with JSON.
    _r = _documented("/key", 200, _all, "a valid key")
    _said = _spec31["paths"]["/key"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["properties"]
    ok(set(_said) == set(_r), "and /key sends every field it is said to: %r" % sorted(set(_said) ^ set(_r)))
    _documented("/openapi.json", 404, _all, "an image with no document")
    bbctl.available = lambda: True
    _r = _documented("/control", 200, _all, "a key that holds both")
    ok(len(_r.get("actions", [])) == 2, "and it lists both")
    for _res, _code in ((True, 200), (False, 502)):
        bbctl.run = lambda name, r=_res: (r, "detail")
        _documented("/control/{action}", _code, _all, "client says %s" % _res, "/control/pause", "POST")
    bbctl.available = lambda: False
    _documented("/control/{action}", 503, _all, "no bzcli", "/control/pause", "POST")
    _documented("/control/{action}", 404, _all, "an unknown action", "/control/explode", "POST")
    bbconfig.available = lambda: True
    _r = _documented("/client", 200, _all, "a reading in hand")
    ok(_r["client"]["selection_notices"] and _r["client"]["drive_selection"], "with the drives in it")
    _documented("/client", 200, _plain_read, "without read:files")
    _body = json.dumps({"key": "num_backup_threads", "value": 4})
    for _res, _code in ((True, 200), (False, 502)):
        bbconfig.write = lambda k, v, r=_res: (r, "detail")
        _documented("/client", _code, _all, "client says %s" % _res, None, "POST", _body)
    _documented("/client", 400, _all, "a malformed body", None, "POST", "{")
    for _p, _at in (("/client", None), ("/tools/{name}", "/tools/version")):
        bbtools.available = lambda name: True
        _documented(_p, 413, _all, "a body over the limit", _at, "POST", None, 1000001)
    bbconfig.available = lambda: False
    _documented("/client", 503, _all, "no bzcli")
    _documented("/client", 503, _all, "no bzcli", None, "POST", _body)
    bbreport.available = lambda: False
    _documented("/report", 503, _all, "no bb-report", None, "POST")
    bbreport.available = lambda: True
    bbreport.start = lambda: ("a0", False)
    bbreport.status = lambda jid: {"job": jid, "state": "running", "started": 1, "error": None} if jid == "a0" else None
    _documented("/report", 202, _all, "a bundle started", None, "POST")
    _documented("/report/{job}", 200, _all, "a job", "/report/a0")
    _documented("/report/{job}", 404, _all, "no such job", "/report/zz")
    _documented("/report/download/{token}", 404, None, "a spent link", "/report/download/zz")
    # A real run of the shortest thing there is, so the record is bbtools' own.
    _argv = bbtools.TOOLS["version"]["argv"]
    bbtools.TOOLS["version"]["argv"] = ["/bin/echo"]
    try:
        _r = _documented("/tools/{name}", 202, _all, "a run started", "/tools/version", "POST")
        for _ in range(100):
            if bbtools.status(_r["id"])["state"] != "running":
                break
            time.sleep(0.05)
        _documented("/tools/job/{id}", 200, _all, "a finished job", "/tools/job/" + _r["id"])
        _documented("/tools", 200, _all, "the list")
        _, _dia = bbapi.create("no names, checks", ["diagnose"])
        _documented("/tools/job/{id}", 200, _dia, "without read:files", "/tools/job/" + _r["id"])
        _documented("/tools/{name}", 400, _all, "an unknown option", "/tools/version", "POST", '{"options": ["x"]}')
        bbtools.available = lambda name: True
        _documented("/tools/{name}", 403, _dia, "a repair without the permission", "/tools/doctor", "POST", '{"options": ["fix"]}')
    finally:
        bbtools.TOOLS["version"]["argv"] = _argv

    # Every route that takes a key answers 401 with no body, and 404 with none
    # when the switch is off, and the document says so of each.
    _open = [(r, m) for r, ms in _spec31["paths"].items() for m, op in ms.items() if op.get("security") != []]
    for _live, _code in ((True, "401"), (False, "404")):
        bbapi.set_enabled(_live)
        _odd = []
        for _route, _m in _open:
            _p = re.sub(r"\{\w+\}", lambda m: {"{action}": "pause", "{name}": "doctor"}.get(m.group(0), "zz"), _route)
            _st, _h, _raw = _call(_p, "bb64_00000000_" + "A" * 43, _m.upper())
            _said = _spec31["paths"][_route][_m]["responses"].get(_code)
            _mixed = _said and "No body when no active key" in _deref(_said)["description"]
            if str(_st) != _code or _raw or _said is None or ("content" in _deref(_said) and not _mixed):
                _odd.append("%s %s" % (_m.upper(), _route))
        ok(not _odd, "%s without a body, as documented, on every route%s: %r"
           % (_code, "" if _live else " with the switch off", _odd))

    # A page on an allowed origin has to be able to read a refusal. A container
    # with no key must still look like one that has no API.
    _origin = "https://dash.example.com"
    bbweb.CORS_ORIGINS = (_origin,)
    _acao = lambda r: (r[0], r[1].get("Access-Control-Allow-Origin"))
    ok(_acao(_call("/status", _all, origin=_origin)) == (404, _origin), "switched off, the 404 can be read by an allowed origin")
    ok(_acao(_call("/status", _all, origin="https://other.example")) == (404, None), "and not by another")
    bbapi.set_enabled(True)
    ok(_acao(_call("/status", "wrong", origin=_origin)) == (401, _origin), "a 401 can be read by an allowed origin")
    ok(_acao(_call("/status", "wrong", origin="https://other.example")) == (401, None), "and not by another")
    with bbapi._mutate():
        bbapi._write([])
    _st, _h, _raw = _call("/status", _all, origin=_origin)
    ok(_st == 404 and not _raw and set(_h.keys()) == {"Server", "Date", "Content-Length"},
       "with no key the 404 carries nothing extra: %r" % sorted(_h.keys()))
finally:
    _server.shutdown()
    _server.server_close()
    for _mod, _n, _v in _kept:
        setattr(_mod, _n, _v)
    with bbapi._mutate():
        bbapi._write(_saved_keys)
    bbapi.set_enabled(True)

# A key made in the terminal while the switch is off does not work, and nothing
# said so.
_cli = importlib.util.spec_from_loader("bbapikey", SourceFileLoader("bbapikey", os.path.join(BETA, "bin", "bb-apikey")))
_apikey = importlib.util.module_from_spec(_cli)
_cli.loader.exec_module(_apikey)


def _apikey_says(*argv):
    out, err, before = io.StringIO(), io.StringIO(), sys.argv
    sys.argv = ["bb-apikey"] + list(argv)
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            _apikey.main()
    finally:
        sys.argv = before
    return out.getvalue(), err.getvalue()


bbapi.set_enabled(False)
for _args in (("create", "--label", "made while off", "--scope", "read"), ("list",)):
    ok("switched off" in _apikey_says(*_args)[1], "bb-apikey %s says the API is switched off" % _args[0])
bbapi.set_enabled(True)
ok(_apikey_says("list")[1] == "", "and says nothing while it is on")

# ---- the container's time beside quiet hours -------------------------------------------
# The windows run in the container's zone and the page is read in the browser's.
def _in_zone(tz, fn):
    """fn() with the container's TZ set to `tz`."""
    before = os.environ.get("TZ")
    os.environ["TZ"] = tz
    time.tzset()
    try:
        return fn()
    finally:
        if before is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = before
        time.tzset()


_SUMMER, _WINTER = 1782000000, 1798500000          # 2026-06-21 00:00 and 2026-12-28 23:20, both UTC
if os.path.isfile("/usr/share/zoneinfo/Europe/London"):
    ok(_in_zone("Europe/London", lambda: bbquiet.clock(_SUMMER)) ==
       {"now": _SUMMER, "zone": "Europe/London", "utc_offset": 3600}, "the clock names the zone and its summer offset")
    ok(_in_zone("Europe/London", lambda: bbquiet.clock(_WINTER))["utc_offset"] == 0, "and its winter one")
    ok(_in_zone("Europe/Lodnon", lambda: bbquiet.clock(_WINTER)) == {"now": _WINTER, "zone": "UTC", "utc_offset": 0},
       "a zone that does not exist is UTC, as the C library has it")
    ok(_in_zone("BST", lambda: bbquiet.clock(_SUMMER)) == {"now": _SUMMER, "zone": "UTC", "utc_offset": 0},
       "so is an abbreviation that names no zone")
    ok(_in_zone("BST-1", lambda: bbquiet.clock(_SUMMER)) == {"now": _SUMMER, "zone": "BST", "utc_offset": 3600},
       "one with an offset is a rule, and keeps its name")
    ok(_in_zone("EST5EDT,M3.2.0,M11.1.0", lambda: bbquiet.clock(_WINTER)) ==
       {"now": _WINTER, "zone": "EST", "utc_offset": -18000}, "a TZ that is a rule goes by its abbreviation")

    def _across():
        """State from before the clocks go back, for times after it."""
        weekly = {"enabled": True, "windows": [dict(DAILY, days=[6], start="20:00", end="21:00")]}
        return (sch.state(weekly, _local(2026, 10, 24, 12, 0)), sch.state(CONF, _local(2026, 10, 24, 23, 0)),
                sch.state(weekly, _local(2026, 10, 18, 22, 0)))
    _st = _in_zone("Europe/London", _across)
    ok(_st[0]["next_start_str"] == "Sun 20:00", "a start after the clocks change is on the new time: %r" % _st[0]["next_start_str"])
    ok(_st[1]["window_end_str"] == "07:00", "so is an end: %r" % _st[1]["window_end_str"])
    ok(_st[2]["next_start_str"] == "Sun 25 Oct 20:00", "a start a week off carries the date: %r" % _st[2]["next_start_str"])
ok(set(bbweb._quiet_body(CONF)["clock"]) == {"now", "zone", "utc_offset"}, "the panel's payload has the clock")
if shutil.which("node"):
    _CLOCK_FNS = ["two", "offsetText", "clockText", "browserOffset", "clockDiffers"]
    _tz_before = os.environ.get("TZ")
    os.environ["TZ"] = "Asia/Tokyo"                # the browser's zone, for node
    try:
        _clocks = _js(bbweb.SETTINGS_HTML, _CLOCK_FNS,
                      "return [[1798500000, 0, 'Europe/London', 0], [1798500000, 19800, 'Asia/Kolkata', 90], [1798500000, -12600, 'X', 0],"
                      " [1798500000, 0, 'UTC', 0]].map(function(c){ return clockText({now: c[0], utc_offset: c[1], zone: c[2]}, c[3]); });")
        _far = _js(bbweb.SETTINGS_HTML, _CLOCK_FNS + ["quietStateText"],
                   "return [clockDiffers({now: 1798500000, utc_offset: 0}), clockDiffers({now: 1798500000, utc_offset: 32400}),"
                   " quietStateText({enabled: true, in_window: true, window_end: 1798527600, window_end_str: '07:00'}),"
                   " quietStateText({enabled: true, next_start: 1798495200, next_start_str: 'Mon 22:00'})];")
    finally:
        os.environ.pop("TZ") if _tz_before is None else os.environ.update(TZ=_tz_before)
    ok(_clocks == ["Container time: 23:20 (Europe/London, UTC+0)", "Container time: 04:51 (Asia/Kolkata, UTC+5:30)",
                   "Container time: 19:50 (X, UTC-3:30)", "Container time: 23:20 (UTC+0)"],
       "the clock is drawn from the server's reading and offset: %r" % _clocks)
    ok(_far == [True, False, "In a window until 07:00.", "Next window: Mon 22:00."],
       "a browser in another zone is told so, and still shows the container's times: %r" % _far)

# ---- a pause until a chosen time, and skipping one window -------------------------------
# A stand-in for the client and its clock: a pause holds for two hours and then ends
# by itself, as the client's does. Threads run where they are started, so an
# action has landed by the next poll.
H = 3600
EVE = _local(2026, 6, 10, 21, 0)         # the Wednesday, an hour before the 22:00-07:00 window


class _Client:
    def __init__(self, now, conf, afresh=True):
        self.now, self.conf, self.until, self.sent, self.who = now, conf, None, [], "here"
        if afresh and os.path.exists(bbquiet.STATE):
            os.unlink(bbquiet.STATE)
        self.restart()

    def restart(self):
        self.sch = bbquiet.Scheduler(self.bzcli, log=lambda m: None, store=bbquiet.STATE)

    def bzcli(self, name):
        self.sent.append(name)
        self.until, self.who = (self.now + 7200 if name == "pause" else None), "here"
        return True, "ok"

    def paused(self):
        return bool(self.until) and self.now < self.until

    def poll(self):
        p = self.paused()
        self.sch.observe({"ok": True, "paused": p, "pause": {"until": int(self.until) if p else None},
                          "pause_label": {"who": self.who} if p else None}, self.conf, self.now)

    def run(self, to):
        """Poll every 20 seconds until `to`. Returns when the backup stopped and started."""
        turns, was = [], self.paused()
        while self.now < to:
            self.poll()
            if self.paused() != was:
                was = not was
                turns.append(("stop" if was else "go", self.now))
            self.now += 20
        # A gap of a minute or two is the client's own deadline passing.
        out = []
        for t in turns:
            if out and out[-1][0] == "go" and t[0] == "stop" and t[1] - out[-1][1] <= 120:
                out.pop()
            else:
                out.append(t)
        return [(what, _wall(at)[5:]) for what, at in out]

    def pause(self, until):
        return self.sch.pause_until(until, self.conf, self.now)

    def skip(self):
        self.sch.skip(self.conf, self.now)

    def state(self):
        return self.sch.state(self.conf, self.now)


NONE = {"enabled": False, "windows": []}
IDLE = {"enabled": False, "windows": [DAILY]}
_thread, threading.Thread = threading.Thread, _Now
try:
    # A one-off pause.
    for _conf, _what in ((NONE, "with no windows"), (IDLE, "with quiet hours disabled")):
        c = _Client(EVE - 9 * H, _conf)
        c.pause(EVE - 3 * H)
        _got = c.run(EVE)
        ok(_got == [("stop", "06-10 12:00"), ("go", "06-10 18:00")] and c.sent == ["pause"] * 3 + ["backup-now"],
           "a six-hour pause lasts, and ends once, %s: %r %r" % (_what, _got, c.sent))
        ok(c.state()["pause_until"] is None, "and leaves nothing behind")
    c = _Client(EVE - 2 * H, CONF)
    c.pause(EVE + 2 * H)
    _st = c.state()
    ok(_st["pause_into_window"] and _st["resumes_str"] == "Thu 07:00" and not _st["in_window"],
       "a pause that ends inside a window says when the backup really starts: %r" % _st["resumes_str"])
    ok(c.run(EVE + 12 * H) == [("stop", "06-10 19:00"), ("go", "06-11 07:00")], "and there is no gap where the two meet")
    ok(c.sent.count("backup-now") == 1, "nor a resume sent between them")
    c = _Client(EVE - 2 * H, CONF)
    c.pause(EVE)
    ok(c.run(EVE + 2 * H) == [("stop", "06-10 19:00"), ("go", "06-10 21:00"), ("stop", "06-10 22:00")],
       "one that ends before a window leaves the window alone")
    c = _Client(EVE - 9 * H, NONE)
    c.pause(EVE - 5 * H); c.run(EVE - 6 * H); c.restart()
    ok(c.run(EVE) == [("go", "06-10 16:00")], "a restart in the middle of a pause keeps to its end")
    c.now = EVE - 9 * H; c.until = None
    c.pause(EVE - 5 * H); c.restart(); c.now += 600
    ok(c.run(EVE) == [("stop", "06-10 12:10"), ("go", "06-10 16:00")], "one asked for just before a restart still happens")
    c = _Client(EVE - 9 * H, NONE)
    c.pause(EVE - 5 * H); c.run(EVE - 8 * H); c.now = EVE; c.until = EVE + H; c.sch.paused_until = c.until
    c.sch._keep(); c.restart(); c.poll()
    ok(c.sent[-1] == "backup-now", "one that ended while the container was down is ended on the way up")

    # A resume by hand.
    c = _Client(EVE - 9 * H, NONE)
    c.pause(EVE); c.run(EVE - 8 * H); c.until = None; _n = len(c.sent)
    c.run(EVE)
    ok(c.sent[_n:] == [] and c.state()["pause_until"] is None, "a resume by hand in the client ends a one-off pause")
    for _conf, _when, _what in ((NONE, EVE - 8 * H, "a one-off pause"), (CONF, EVE + 2 * H, "a one-off pause inside a window")):
        for _after in (20, 200):                    # just after a restart, and just after the pause itself
            c = _Client(_when, _conf)
            c.pause(_when + 4 * H); c.run(_when + _after)
            if _after == 200:
                c.restart(); c.poll()

            def _slow(c=c):
                """bzcli at work: the pause goes, and the poll loop sees that first."""
                c.until = None
                for _ in range(3):
                    c.poll(); c.now += 20
                return True, "ok"
            _n = len(c.sent); c.sch.resume(_slow, c.conf, c.now)
            c.run(_when + 5 * H)
            ok("pause" not in c.sent[_n:] and c.state()["pause_until"] is None and not c.paused(),
               "the Resume button ends %s %d seconds in: %r" % (_what, _after, c.sent[_n:]))
    ok(c.state()["override_until"] == int(_local(2026, 6, 11, 7, 0)), "and the window too, until it ends")
    ok(c.run(_local(2026, 6, 11, 23, 0)) == [("stop", "06-11 22:00")], "the next window pauses again")
    c = _Client(EVE, NONE)
    c.pause(EVE + 4 * H); c.run(EVE + 600)
    ok(c.sch.resume(lambda: (False, "no"), c.conf, c.now) == (False, "no") and c.state()["pause_until"],
       "a Resume that failed leaves the pause as it was")
    # The client's file can show the old pause for a poll after bzcli is done.
    for _conf, _want in ((NONE, [("stop", "06-11 00:12")]), (CONF, [("stop", "06-11 00:12"), ("go", "06-11 00:40")])):
        c = _Client(EVE + 2 * H, _conf)
        c.pause(EVE + 4 * H); c.run(EVE + 3 * H + 600)
        c.sch.resume(lambda: (c.pause(EVE + 6 * H), (True, "ok"))[1], c.conf, c.now)
        c.poll(); c.until = None; c.now += 2; _n = len(c.sent); _from = c.now
        c.run(_from + 600)
        ok(c.sent[_n:] == ["pause"] and c.paused() and c.state()["pause_until"] == EVE + 6 * H,
           "a pause asked for while bzcli resumes is the newer request, and is sent: %r" % c.sent[_n:])
        c.sch.undo("pause")
        ok(c.run(EVE + 6 * H) == [("go", _wall(_from + 600)[5:])], "and undoing it leaves the backup running")
    c = _Client(EVE + 2 * H, CONF)
    c.run(EVE + 3 * H)
    c.sch.resume(lambda: (setattr(c, "until", None), c.pause(EVE + 6 * H), c.sch.undo("pause"), (True, "ok"))[3], c.conf, c.now)
    ok(c.run(EVE + 5 * H) == [], "one that is undone before bzcli is done leaves the resume to count")
    c = _Client(EVE, NONE)
    c.pause(EVE + 4 * H); c.run(EVE + 600); c.until = None
    c.pause(EVE + 5 * H); _n = len(c.sent); c.run(EVE + H)
    ok(c.sent[_n:] == ["pause"] and c.paused() and c.state()["pause_until"] == EVE + 5 * H,
       "a pause asked for before a poll has seen the last one ended by hand is sent: %r" % c.sent[_n:])
    # What the pages and the terminal say about it: the end that was asked for, and
    # not the two hours in the client's own record.
    _rec = lambda c: {"paused": True, "reason": "action_pause_backup", "until": int(c.until)}
    _real_now, bbquiet.time.time = bbquiet.time.time, lambda: c.now
    try:
        for _conf, _at, _until, _want in (
                (NONE, EVE - 9 * H, EVE - 5 * H, ("One-off pause", "Wed 16:00")),
                (CONF, EVE - H, EVE + 2 * H, ("One-off pause", "Thu 07:00")),
                (CONF, EVE + 2 * H, None, ("Paused for quiet hours", "07:00"))):
            bbquiet.save(_conf)
            c = _Client(_at, _conf)
            if _until:
                c.pause(_until)
            c.poll(); c.now += 60; c.poll()
            _got = bbdata.pause_label(_rec(c))
            ok((_got["title"], _got["until_str"], _got["until"]) == _want + (int(c.until),), "a pause is named with its own end: %r" % _got)
        c = _Client(EVE, NONE)
        bbquiet.save(NONE); c.until = c.now + 900
        ok(bbdata.pause_label(_rec(c))["title"] == "Paused from here", "a pause that is not ours keeps the client's words")
        c.pause(EVE + H); c.poll(); c.now += 200; c.poll(); c.sch.undo("pause"); c.poll(); c.now += 5; c.poll(); c.pause(EVE + 3 * H)
        ok(c.state()["settling"] and not c.paused(), "a pause asked for just after a resume says that it is about to start")
        c.run(c.now + 120)
        ok(c.paused() and not c.state()["settling"], "and then it does")
    finally:
        bbquiet.time.time = _real_now
        if os.path.exists(bbquiet.CONF):
            os.unlink(bbquiet.CONF)
    # Several requests before one poll. None of them may leave a resume behind that
    # would later end a pause set by hand.
    def _resumed(c):
        c.until = None
        return True, "ok"

    def _changed_mind(c):
        c.pause(EVE + 6 * H); c.sch.undo("pause")
        return _resumed(c)
    for _what, _go in (
            ("a new pause and then Resume", lambda c: (c.pause(EVE + 6 * H), c.sch.resume(lambda: _resumed(c), c.conf, c.now))),
            ("a pause undone while bzcli resumes", lambda c: c.sch.resume(lambda: _changed_mind(c), c.conf, c.now))):
        for _conf in (NONE, CONF):
            c = _Client(EVE + 2 * H, _conf)
            c.pause(EVE + 5 * H); c.run(EVE + 2 * H + 600); _n = len(c.sent)
            _go(c); c.run(EVE + 2 * H + 630); c.until, c.who = c.now + 7200, "here"
            c.run(EVE + 2 * H + 1200)
            ok(c.sent[_n:] == [] and c.paused(), "%s leaves a pause set by hand after it alone: %r" % (_what, c.sent[_n:]))
    c = _Client(EVE + 2 * H, CONF)
    c.run(EVE + 3 * H); c.until = None; c.pause(EVE + 5 * H); c.sch.undo("pause"); _n = len(c.sent)
    ok(c.run(EVE + 4 * H) == [] and c.sent[_n:] == [] and not c.paused(),
       "a pause and its undo before a poll do not lose a resume made in the client: %r" % c.sent[_n:])
    c = _Client(EVE, NONE)
    c.pause(EVE + 4 * H); c.run(EVE + 600); c.pause(EVE + 6 * H); _n = len(c.sent)
    ok(c.sch.paused_until is None and (c.poll(), c.sch.paused_until)[1] == c.until, "a pause still in force is on record again")
    c.run(EVE + 2 * H)
    ok(c.sent[_n:] == [], "and is not sent twice")
    c = _Client(EVE + 2 * H, CONF)
    c.run(EVE + 3 * H); c.until = None; c.run(EVE + 3 * H + 200)
    ok(c.state()["override_until"], "a backup started by hand inside a window runs")
    c.pause(EVE + 5 * H)
    _st = c.state()
    ok(not _st["pause_into_window"] and _st["resumes_str"] is None and _st["override_until"] is None,
       "and paused once after that, it is due to start when that pause ends")
    ok(c.run(EVE + 26 * H) == [("stop", "06-11 00:03"), ("go", "06-11 02:00"), ("stop", "06-11 22:00")],
       "which it does, and stays running until the next window")
    for _until, _undo, _want, _what in (
            (EVE + 5 * H, True, [("go", "06-11 01:00")], "undoing that pause starts the backup again"),
            (EVE + 5 * H, False, [("go", "06-11 02:00")], "so does its end, over a restart"),
            (EVE + 11 * H, False, [("go", "06-11 08:00")], "one that outlasts the window ends at its own time")):
        c = _Client(EVE + 2 * H, CONF)
        c.run(EVE + 3 * H); c.until = None; c.run(EVE + 3 * H + 200)
        c.pause(_until); c.run(EVE + 4 * H); c.restart(); c.poll()
        if _undo:
            c.sch.undo("pause")
        _n = len(c.sent)
        ok(c.run(EVE + 24 * H) == _want and c.sent[_n:].count("backup-now") == 1, "%s: %r" % (_what, c.sent[_n:]))
    c = _Client(EVE + 2 * H, CONF)
    c.run(EVE + 3 * H); c.until = None; c.run(EVE + 3 * H + 200); c.pause(EVE + 5 * H); c.run(EVE + 4 * H)
    c.conf = NONE; c.poll(); c.conf = CONF
    ok(c.run(EVE + 12 * H) == [("go", "06-11 07:00")], "a window taken away meanwhile is not held off when it is put back")
    c = _Client(EVE, NONE)
    c.until = EVE + 7000; c.pause(EVE + H)
    ok(c.run(EVE + 3 * H) == [("go", "06-10 22:00")], "a pause already set by hand ends at the time chosen for it")
    c = _Client(EVE, NONE)
    c.until, c.who = EVE + 7000, "client"; c.pause(EVE + H); c.run(EVE + H + 600)
    ok(c.sent == [], "and one the client chose is left to the client")
    # bzcli can take the better part of a minute, so its answer lands later.
    c = _Client(EVE, NONE)
    c.pause(EVE + 4 * H); c.poll(); c.until = None; c.now += 2
    c.sch.resume(lambda: (True, "ok"), c.conf, c.now); c.now += 20
    c.until = c.now + 7200; c.run(EVE + H)
    ok(not c.paused(), "a pause that lands after the Resume button is ended as well")
    c = _Client(EVE, NONE)
    c.pause(EVE + 4 * H); c.run(EVE + 600)
    c.sch.runner = lambda name: (c.sent.append(name), (True, "ok"))[1]
    c.sch.undo(); c.poll(); c.now += 2; c.pause(EVE + 5 * H); c.run(c.now + 40)
    c.sch.runner = c.bzcli; c.until = None; c.run(EVE + H)
    ok(c.sent[-1] == "pause" and c.paused() and c.state()["pause_until"],
       "a pause asked for while the last resume is on its way is not taken for ended by hand: %r" % c.sent)
    c = _Client(EVE, NONE)
    c.until, c.who = EVE + 7000, "unknown"; c.pause(EVE + H); c.run(EVE + H + 600)
    ok(c.sent == [], "as is one for a reason that is not known")

    # Undo, and a second request.
    c = _Client(EVE - 9 * H, NONE)
    c.pause(EVE); c.run(EVE - 8 * H); c.pause(EVE - 7 * H); c.run(EVE - 7 * H - 60)
    ok(c.run(EVE) == [("go", "06-10 14:00")], "a new pause replaces the old one, sooner end and all")
    c = _Client(EVE - 9 * H, NONE)
    c.pause(EVE); c.run(EVE - 8 * H); c.sch.undo()
    ok(c.run(EVE)[0] == ("go", "06-10 13:00") and c.sent[-1] == "backup-now", "undoing a pause starts the backup")

    # Skipping a window.
    c = _Client(EVE, CONF)
    ok(c.state()["can_skip"] == "next", "outside a window the page offers the next one")
    c.skip(); c.skip()
    _st = c.state()
    ok([s["text"] for s in _st["skips"]] == ["Wed 22:00 to 07:00"] and _st["next_start_str"] == "Thu 22:00" and _st["can_skip"] is None,
       "a second click does not skip a second night: %r" % _st["skips"])
    c.run(EVE + 2 * H); c.restart()
    ok(c.run(EVE + 26 * H) == [("stop", "06-11 22:00")], "the skipped window passes, over a restart, and the next one pauses")
    ok(c.state()["skips"] == [] and "skips" not in json.load(open(bbquiet.STATE)), "and the skip has gone with it")
    c = _Client(EVE + 2 * H, CONF)
    c.run(EVE + 3 * H)
    ok(c.state()["can_skip"] == "this", "inside a window the page offers the rest of it")
    c.skip(); _sent = len(c.sent)
    ok(c.run(EVE + 3 * H + 60) == [("go", "06-11 00:00")] and not c.state()["in_window"], "skipping it starts the backup")
    c.restart()
    ok(c.run(EVE + 26 * H) == [("stop", "06-11 22:00")] and c.sent[_sent:].count("backup-now") == 1, "until the next night, over a restart")
    c = _Client(EVE + 2 * H, CONF)
    c.run(EVE + 3 * H); c.skip(); c.run(EVE + 4 * H); c.sch.undo("skip")
    ok(c.run(EVE + 5 * H) == [("stop", "06-11 01:00")], "undoing a skip inside the window pauses again")
    c = _Client(EVE + 2 * H, CONF)
    c.run(EVE + 3 * H); c.skip(); c.bzcli = lambda name: (c.sent.append(name), (False, "no"))[1]; c.sch.runner = c.bzcli
    _n = len(c.sent); c.run(EVE + 3 * H + 700)
    ok(c.sent[_n:] == ["backup-now"] * 3, "a resume for a skip is asked for again while the pause is in force: %r" % c.sent[_n:])

    # Windows that overlap or meet.
    _two = {"enabled": True, "windows": [DAILY, dict(DAILY, start="23:00", end="01:00")]}
    c = _Client(EVE, _two)
    c.skip(); _st = c.state()
    ok(_st["skips"][0]["beside"] == "Wed 23:00 to 01:00" and _st["next_start_str"] == "Wed 23:00" and _st["can_skip"] == "other",
       "a window that covers some of the same time is named: %r" % _st["skips"])
    ok(c.run(EVE + 11 * H) == [("stop", "06-10 23:00"), ("go", "06-11 01:00")], "and is not skipped with it")
    c = _Client(EVE, _two)
    c.skip(); c.skip()
    ok(c.run(EVE + 11 * H) == [] and [s["beside"] for s in c.state()["skips"]] == [], "asked for, it is skipped too")
    _two["windows"][1] = dict(DAILY, end="23:00")
    c = _Client(EVE, _two)
    c.skip()
    ok(c.run(EVE + 11 * H) == [("stop", "06-10 22:00"), ("go", "06-10 23:00")], "two with the same start are told apart by the end")
    _two["windows"] = [dict(DAILY, end="23:00"), dict(DAILY, start="23:00", end="01:00")]
    c = _Client(EVE, _two)
    c.skip()
    ok(c.run(EVE + 11 * H) == [("stop", "06-10 23:00"), ("go", "06-11 01:00")], "of two that meet, only the first is skipped")

    _two["windows"] = [DAILY, dict(DAILY, start="23:00", end="01:00"), dict(DAILY, start="05:00", end="08:00")]
    c = _Client(EVE, _two)
    for _want in ("next", "other", "other", None, None):
        ok(c.state()["can_skip"] == _want, "of three that overlap the page offers each in turn: %r" % c.state()["can_skip"])
        c.skip()
    ok(c.run(EVE + 26 * H) == [("stop", "06-11 22:00")], "and with all of them skipped the backup runs until the next night")

    # A skip never outlives its window.
    for _new, _what in ((NONE, "removed"), ({"enabled": True, "windows": [dict(DAILY, start="21:30")]}, "changed"),
                        ({"enabled": True, "windows": [dict(DAILY, end="06:00")]}, "cut short")):
        c = _Client(EVE, CONF)
        c.skip(); c.conf = _new; c.poll()
        ok(c.sch.skips == [] and c.state()["skips"] == [], "a window that is %s takes its skip with it" % _what)
    c = _Client(EVE + 24 * H, {"enabled": True, "windows": [dict(DAILY, days=[2])]})
    c.skip()
    ok(c.state()["next_start_str"] == "Wed 24 Jun 22:00", "a weekly window still has a next time: %r" % c.state()["next_start_str"])
    for _conf in (NONE, IDLE):
        try:
            _Client(EVE, _conf).skip(); _why = None
        except ValueError as exc:
            _why = str(exc)
        ok(_why == "There is no quiet hours window to skip.", "with nothing to skip that is the answer: %r" % _why)

    # The two together.
    c = _Client(EVE, CONF)
    c.skip()
    ok(c.pause(EVE + H) is False and c.state()["skips"], "a pause that ends before the skipped window leaves the skip")
    ok(c.run(EVE + 12 * H) == [("stop", "06-10 21:00"), ("go", "06-10 22:00")], "and both are kept to")
    c = _Client(EVE, CONF)
    c.skip()
    ok(c.pause(EVE + 2 * H) is True and not c.state()["skips"], "one that reaches into it ends the skip, and says so")

    # The state file of an earlier version, and one that has been damaged.
    for _held, _want in (({"active": False, "paused_until": None, "override_until": IN + H}, (None, [])),
                         ({"one_off": True, "skips": [[1], ["a", 2], 5, [3, 4]]}, (None, [[3, 4]])),
                         ({"one_off": "soon", "skips": "x"}, (None, [])), ({"one_off": 1e300}, (1e300, []))):
        with open(bbquiet.STATE, "w", encoding="utf-8") as fh:
            json.dump(_held, fh)
        c = _Client(EVE, NONE, afresh=False)
        ok((c.sch.one_off, c.sch.skips) == _want and (c.poll(), c.sent)[1] == [], "a state file of %r loads" % (_held,))

    # Across the end of summer time, in the container's zone.
    def _autumn():
        at = _local(2026, 10, 24, 20, 0)
        c = _Client(at, NONE)
        c.pause(bbquiet.asked_until({"at": "07:00"}, at))
        c.run(_local(2026, 10, 25, 9, 0))
        return c.sent[-1], _wall(c.sch.last["at"]), c.sch.last["at"] - at
    _got = _in_zone("Europe/London", _autumn)
    ok(_got == ("backup-now", "2026-10-25 07:00", 12 * H), "a pause to 07:00 ends at 07:00 after the clocks change: %r" % (_got,))
finally:
    threading.Thread = _thread


# A time of day on the container's clock.
def _next(day, hour, minute, at, dst=-1):
    now = time.mktime((2026,) + day + (hour, minute, 0, 0, 0, dst))
    t = bbquiet.next_at(at, now)
    return _wall(t)[5:], (t - now) / 60


for _args, _want, _what in (
        (((6, 10), 21, 0, "07:00"), ("06-11 07:00", 600), "the next morning"),
        (((6, 10), 3, 0, "07:00"), ("06-10 07:00", 240), "the same morning before seven"),
        (((6, 10), 7, 0, "07:00"), ("06-11 07:00", 1440), "at seven, a day on"),
        (((10, 25), 1, 45, "01:30", 1), ("10-25 01:30", 45), "the second time an hour is shown"),
        (((10, 25), 0, 45, "01:30"), ("10-25 01:30", 45), "the first time"),
        (((3, 29), 0, 45, "01:30"), ("03-29 02:30", 45), "a time that is never shown")):
    _got = _in_zone("Europe/London", lambda: _next(*_args))
    ok(_got == _want, "%s: %r" % (_what, _got))
for _bad in ({"until": EVE - 1}, {"until": EVE}, {"until": True}, {"until": float("nan")}, {"until": float("inf")},
             {"until": -float("inf")}, {"until": "1"}, {"until": None}, {}, {"until": EVE + bbquiet.AHEAD + 1}, {"until": 10 ** 400},
             {"at": "25:00"}, {"at": ""}, {"at": 7}, {"at": "7:00"}, {"at": "07:00\n"}, {"hours": True}, {"hours": 0}, {"hours": 10 ** 400}):
    try:
        _why = "accepted: %r" % bbquiet.asked_until(_bad, EVE)
    except ValueError as exc:
        _why = None if str(exc).endswith(".") else str(exc)
    ok(_why is None, "a pause until %.40r is refused in words: %s" % (_bad, _why or "yes"))
ok(bbquiet.asked_until({"until": EVE + bbquiet.AHEAD}, EVE) == EVE + bbquiet.AHEAD and
   bbquiet.asked_until({"hours": 4}, EVE) == EVE + 4 * H, "a week ahead is allowed, and hours are counted from now")

# The locks. Requests come in on other threads while the poll loop decides.
if os.path.exists(bbquiet.STATE):
    os.unlink(bbquiet.STATE)
_gate, _held_up = threading.Event(), threading.Event()
sch = bbquiet.Scheduler(lambda name: (_held_up.set(), _gate.wait(20), (True, "ok"))[2], log=lambda m: None, store=bbquiet.STATE)


def _finishes(fn, wait=10):
    """Whether fn() returns while whatever is in the way is still in the way."""
    t = threading.Thread(target=fn, daemon=True)
    t.start(); t.join(wait)
    return not t.is_alive()


sch.pause_until(EVE + H, NONE, EVE); sch.observe(API_RUNNING, NONE, EVE)
ok(_held_up.wait(10) and _finishes(lambda: (sch.state(NONE, EVE), sch.undo())), "nothing waits for bzcli")
_button = threading.Thread(target=lambda: sch.resume(lambda: (_gate.wait(20), "ok"), NONE, EVE), daemon=True)
_button.start()
ok(_finishes(lambda: (sch.state(NONE, EVE), sch.observe(API_RUNNING, NONE, EVE), sch.pause_until(EVE + H, NONE, EVE))),
   "nor for the Resume button's")
_gate.set(); _button.join(10)
with bbapi._mutate():
    _req = threading.Thread(target=lambda: sch.pause_until(EVE + 2 * H, NONE, EVE), daemon=True)
    _req.start(); time.sleep(0.2)
    ok(_req.is_alive() and _finishes(lambda: sch.state(NONE, EVE)), "a request that waits for the store's lock holds up no page")
_req.join(10)
_stop_at, _faults = time.time() + 1.5, []


def _hammer(*calls):
    n = 0
    while time.time() < _stop_at:
        n += 1
        try:
            calls[n % len(calls)](n)
        except Exception as exc:
            _faults.append(repr(exc))


_threads = [threading.Thread(target=_hammer, args=a, daemon=True) for a in (
    (lambda n: sch.pause_until(EVE + H + n, CONF, EVE), lambda n: sch.undo("pause")),
    (lambda n: sch.skip(CONF, EVE), lambda n: sch.undo("skip")),
    (lambda n: sch.resume(lambda: (True, "ok"), CONF, EVE), lambda n: sch.state(CONF, EVE)),
    (lambda n: sch.observe(API_RUNNING, CONF, EVE + n), lambda n: sch.observe(_paused(EVE + 7200), CONF, EVE + n)))]
for _t in _threads:
    _t.start()
for _t in _threads:
    _t.join(20)
ok(not any(_t.is_alive() for _t in _threads) and not _faults, "requests and polls together neither stick nor fail: %r" % _faults[:2])
with open(bbquiet.STATE, encoding="utf-8") as fh:
    ok(json.load(fh) == sch._held(), "and the file ends up with the last word")
os.unlink(bbquiet.STATE)

# The routes, over HTTP, with the schedule's file left as it was.
_before = (bbweb._quiet, bbweb._latest, bbweb.bbctl.run, bbweb.bbctl.available, bbconfig.available, bbconfig._client_launched)
_conf_before = bbquiet.load()
bbquiet.save(CONF)
bbweb._quiet = bbquiet.Scheduler(lambda name: (True, "ok"), log=lambda m: None, store=bbquiet.STATE)
_httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
threading.Thread(target=_httpd.serve_forever, daemon=True).start()
_err, sys.stderr = sys.stderr, io.StringIO()
try:
    bbconfig.available = bbweb.bbctl.available = lambda: True
    bbweb.bbctl.run = lambda name: (True, "done")
    bbweb._latest = {"ok": True}
    bbconfig._client_launched = lambda: False
    _st, _got = _post("/manage/quiet/pause", '{"hours": 4}')
    ok(_st == 200 and abs(_got["state"]["pause_until"] - time.time() - 4 * H) < 30 and _got["state"]["waiting"] is True,
       "a pause can be asked for before the client is up, and says that it waits")
    bbconfig._client_launched, bbdata.signed_in = lambda: True, lambda: False
    ok(_post("/manage/quiet/pause", '{"hours": 4}')[1]["state"]["waiting"] is True, "and before anybody has signed in to it")
    bbdata.signed_in = lambda: True
    _st, _got = _post("/manage/quiet/pause", '{"at": "07:00"}')
    ok(_got["state"]["pause_until_str"].endswith("07:00") and _got["state"]["waiting"] is False and "clock" in _got,
       "a time of day is read on the container's clock")
    ok(_post("/manage/quiet/skip", "{}")[1]["state"]["skips"], "a window can be skipped")
    ok(_post("/manage/quiet/pause", json.dumps({"until": time.time() + 6 * 86400}))[1].get("note"),
       "a pause that ends a skip says so")
    ok(_post("/manage/control/backup-now", "{}")[0] == 200 and not bbweb._quiet.one_off, "the Resume button cancels the pause")
    _post("/manage/quiet/pause", '{"hours": 1}')
    _rec, _secret = bbapi.create("resume", ["control:backup-now"])
    ok(_post("/api/v1/control/backup-now", "{}", Authorization="Bearer " + _secret)[0] == 200 and not bbweb._quiet.one_off,
       "and so does the API's backup-now")
    bbapi.revoke(_rec["id"])
    _post("/manage/quiet/pause", '{"hours": 1}'); _post("/manage/quiet/skip", "{}")
    _got = _post("/manage/quiet/undo", '{"what": "pause"}')[1]["state"]
    ok(_got["pause_until"] is None and _got["skips"], "undo takes back the one it names")
    ok(_post("/manage/quiet/undo", "{}")[1]["state"]["skips"] == [], "and both when it names neither")
    for _b in ('{"until": true}', '{"until": NaN}', '{"until": Infinity}', '{"until": 1}', '{"until": 99999999999}', "{}", "[]"):
        _st, _got = _post("/manage/quiet/pause", _b)
        ok(_st == 400 and _got.get("error"), "%s is answered 400: %r" % (_b, _got.get("error")))
    ok(_post("/manage/quiet/undo", '{"what": "all"}')[0] == 400, "so is undoing something else")
    ok(_post("/manage/quiet/skip", "{}", **{"X-Requested-With": ""})[0] == 403, "and a request from another site is refused")
    ok(bbquiet.load() == CONF, "none of it touches the schedule, which is what gets exported")
finally:
    sys.stderr = _err
    _httpd.shutdown(); _httpd.server_close()
    (bbweb._quiet, bbweb._latest, bbweb.bbctl.run, bbweb.bbctl.available, bbconfig.available, bbconfig._client_launched) = _before
    bbdata.signed_in = _signed_in
    bbquiet.save(_conf_before)
    if os.path.exists(bbquiet.STATE):
        os.unlink(bbquiet.STATE)

# The pages. The Settings page runs as it does for the unsaved edits above.
for _name in ("SETTINGS_HTML", "STATUS_HTML"):
    _page = getattr(bbweb, _name)
    _ids = re.findall(r' id="([^"]+)"', _page.split("<script>")[0])
    ok(len(_ids) == len(set(_ids)) and {"once-at", "once-skip", "quiet-clock"} <= set(_ids), "%s has the controls once" % _name)
    ok('<label for="once-at">' in _page, "and a label on the time")
if shutil.which("node"):
    _ONCE_JS = _EDITS_JS[:_EDITS_JS.index("settle().then(function(){\n  el('win-add')")] + r"""
var base = {enabled: true, in_window: false, next_start: 1, next_start_str: 'Wed 22:00', can_skip: 'next', morning: 'tomorrow'};
var clock = {now: 1798500000, zone: 'UTC', utc_offset: 0}, asked = [], inner = global.fetch;
stored['manage/quiet'].state = base; stored['manage/quiet'].clock = clock;
global.fetch = function(url, opt){
  if(opt && opt.method === 'POST') asked.push([url, JSON.parse(opt.body)]);
  return inner(url, opt);
};
settle().then(poll).then(function(){
  el('win-add').fire('click'); el('quiet-enabled').checked = true; el('quiet-enabled').fire('change');
  el('once-at').value = '05:30';
  out.before = [el('once-skip').textContent, el('once-morning').textContent, el('once-undo-skip').hidden, el('once-state').hidden];
  var st = Object.assign({}, base, {can_skip: null, pause_until: 5, pause_until_str: 'Thu 05:30', waiting: true, pause_into_window: true,
    resumes_str: 'Thu 07:00', skips: [{text: 'Wed 22:00 to 07:00', beside: 'Wed 23:00 to 01:00'}]});
  ['pause', 'skip', 'undo'].forEach(function(w){ stored['manage/quiet/' + w] = {state: st, clock: clock, config: {enabled: false, windows: []}, note: 'So.'}; });
  el('once-set').fire('click'); el('once-skip').fire('click');       // the second while the first is out
  return settle();
}).then(function(){
  el('once-skip').fire('click'); return settle();
}).then(function(){
  look('after'); out.time = el('once-at').value;
  out.text = el('once-state').textContent; out.note = el('once-msg').textContent;
  out.shown = [el('once-skip').hidden, el('once-undo-skip').hidden, el('once-undo-pause').hidden];
  refuse = true; el('once-1h').fire('click'); return settle();
}).then(function(){
  out.error = el('once-err').textContent; look('refused'); out.asked = asked; console.log(JSON.stringify(out));
});
"""
    _run = subprocess.run(["node", "-e", _ONCE_JS], capture_output=True, text=True, timeout=60,
                          input="\n".join(re.findall(r"<script>(.*?)</script>", bbweb.SETTINGS_HTML, re.S)))
    _got = json.loads(_run.stdout) if _run.returncode == 0 and _run.stdout else {"error": _run.stderr[-1500:]}
    ok(_got.get("before") == ["Skip the next window", "Pause until 07:00 tomorrow", True, True], "the buttons follow the state: %r" % _got)
    ok(_got.get("after") == [1, True, False] and _got.get("refused") == [1, True, False] and _got.get("time") == "05:30",
       "a pause or a skip leaves unsaved windows and the typed time alone: %r" % _got.get("after"))
    ok(_got.get("asked") == [["manage/quiet/pause", {"at": "05:30"}], ["manage/quiet/skip", {}], ["manage/quiet/pause", {"hours": 1}]],
       "the time goes as it was typed, and one request at a time: %r" % _got.get("asked"))
    ok(_got.get("text") == "One-off pause until Thu 05:30. It starts once the client is running and signed in. "
       "Quiet hours cover that time, so the backup stays paused until Thu 07:00. Skipping the window Wed 22:00 to 07:00. "
       "The window Wed 23:00 to 01:00 covers some of the same time and is not skipped.", "the line says all of it: %r" % _got.get("text"))
    ok(_got.get("shown") == [True, False, False] and _got.get("note") == "So." and _got.get("error") == "no",
       "undo appears, and a refusal is shown: %r" % _got)
    _got = _js(bbweb.SETTINGS_HTML, ["quietStateText"],
               "var st = {enabled: true, in_window: true, window_end_str: '07:00', active: true};"
               "return [quietStateText(st), quietStateText(Object.assign({pause_until: 5}, st)),"
               " quietStateText(Object.assign({pause_until: 5, pause_into_window: true}, st))];")
    ok(_got == ["In a window until 07:00. Paused by quiet hours.", "In a window until 07:00.",
                "In a window until 07:00. Paused by quiet hours."], "a pause the window does not hold is not put down to it: %r" % _got)
    _said = _js(bbweb.STATUS_HTML, ["esc", "two", "browserOffset", "clockDiffers", "renderNotices"],
                "var box = {}; global.document = {getElementById: function(){ return box; }};"
                "return [{active: true, in_window: true, enabled: true, window_end_str: '07:00'},"
                " {active: true, pause_until: 5, pause_until_str: 'Thu 05:30'},"
                " {active: true, pause_until: 5, pause_until_str: 'Thu 05:30', pause_into_window: true, resumes_str: 'Thu 07:00'},"
                " {active: true, enabled: true}].map(function(q){ renderNotices({paused: true, health: [], quiet: q});"
                " return box.innerHTML.replace(/<[^>]*>/g, ''); });")
    ok(_said == ["Paused for quiet hours. The backup starts again when the window ends, at 07:00.",
                 "Paused until Thu 05:30. The backup starts again then.",
                 "Paused until Thu 05:30. Quiet hours cover that time, so the backup stays paused until Thu 07:00.",
                 "Backup resuming. The pause is over, and the backup is being started again."],
       "the Status tab agrees: %r" % _said)
# ---- before the first sign-in ---------------------------------------------------------
# Three states that used to read as an idle backup. What tells them apart is on
# the disk and in the process table, so both are stood up here.
_kept = [(bbdata, n, getattr(bbdata, n)) for n in ("BZINFO", "RPTS", "PROC", "CLIENT_LAUNCHED")]
_su = os.path.join(FIX, "sign-in")
os.makedirs(_su + "/rpts")
os.makedirs(_su + "/proc")
bbdata.BZINFO, bbdata.RPTS = _su + "/bzinfo.xml", _su + "/rpts"
bbdata.PROC, bbdata.CLIENT_LAUNCHED = _su + "/proc", _su + "/launched"


def _procs(*cmdlines):
    shutil.rmtree(_su + "/proc")
    os.makedirs(_su + "/proc/self")
    for i, cmd in enumerate(cmdlines):
        os.makedirs("%s/proc/%d" % (_su, 100 + i))
        with open("%s/proc/%d/cmdline" % (_su, 100 + i), "wb") as fh:
            fh.write(cmd)


def _stage():
    st = bbdata.setup_state()
    return st["stage"] if st["signed_in"] == (st["stage"] == "signed_in") else st


try:
    _procs(b"find\0/x\0-iname\0bzdoinstall.exe\0",
           b"Z:\\usr\\local\\lib\\installer-redraw.exe\0bzdoinstall.exe\0-doinstall\0")
    ok(_stage() == "installing", "no client yet: being installed, and a program that only names the installer is not it")
    for _cmd in (b"bzdoinstall.exe\0-doinstall\0C:\\bzextract\0", b"C:\\bzextract\\bzdoinstall.exe\0-doinstall\0",
                 b"/config/wine/drive_c/bzextract/bzdoinstall.exe\0"):
        _procs(_cmd)
        ok(_stage() == "sign_in", "the installer is open: %r" % _cmd)
    _procs(b"C:\\Program Files\\Backblaze\\bzbui.exe\0-noquiet\0")
    ok(_stage() == "installing", "a client on the disk is not a closed installer until start-up has launched it")
    open(bbdata.CLIENT_LAUNCHED, "w").close()
    ok(_stage() == "closed", "the installer was closed before the sign-in")
    _d = bbdata.gather(None)
    ok(_d["setup"] == {"signed_in": False, "stage": "closed"}, "every snapshot carries it")
    ok(bbweb.snapshot_to_json(dict(_d))["setup"] == _d["setup"], "the Monitor's page gets it")
    _keep_latest, bbweb._latest = bbweb._latest, bbweb.snapshot_to_json(dict(_d))
    _srv = bbweb.ThreadingHTTPServer(("127.0.0.1", 0), bbweb.Handler)
    threading.Thread(target=_srv.serve_forever, daemon=True).start()
    _con = http.client.HTTPConnection("127.0.0.1", _srv.server_address[1], timeout=10)
    _con.request("GET", "/manage/status")
    ok(json.loads(_con.getresponse().read()).get("setup") == _d["setup"], "and so does the Status tab")
    _con.close(); _srv.shutdown(); _srv.server_close()
    bbweb._latest = _keep_latest
    ok(bbweb.api_v1_payload(dict(_d, state="Idle"))["state"] == "Idle", "the API's state field keeps its old value")
    _procs(b"bzdoinstall.exe\0")
    for _file in (bbdata.BZINFO, bbdata.RPTS + "/bzserv_version.txt"):
        open(_file, "w").close()
        ok(_stage() == "signed_in", "either file is a sign-in, whatever is running: %s" % os.path.basename(_file))
        os.remove(_file)
finally:
    for _mod, _n, _v in _kept:
        setattr(_mod, _n, _v)

# bb-health's longer OK, through each of its readers in Python and the pages.
_line = re.findall(r'^ *echo "(\w+ [^"$]*sign-in[^"$]*)"', open(os.path.join(BETA, "bin", "bb-health"), encoding="utf-8").read(), re.M)[0]
ok(_line.startswith("OK "), "bb-health waiting for the sign-in is still an OK: %r" % _line)
_cond = bbnotify.conditions({"ok": True}, _line)
ok(_cond["stalled"] is False, "the notifier does not take the longer OK for a stall")
_was, _fired = {n: getattr(bbnotify, n) for n in ("health_verdict", "BB_HEALTH", "_state_load", "_state_save")}, []
_mem = {}
try:
    bbnotify.BB_HEALTH = __file__        # observe() asks only whether it exists
    bbnotify._state_load = lambda: json.loads(json.dumps(_mem))
    bbnotify._state_save = lambda st: _mem.update(st)
    for _verdict in ("OK", _line, "OK", "HANG 25 min", _line):
        bbnotify.health_verdict = lambda: _verdict
        _fired.append(len(bbnotify.observe({"ok": True, "build": "x"}, dict(bbnotify.load(), events={"stalled": True}),
                                           deliver=lambda *a, **k: None)))
finally:
    for _n, _v in _was.items():
        setattr(bbnotify, _n, _v)
ok(_fired[:4] == [0, 0, 0, 1], "it fires nothing for that line, and still fires for a real stall: %r" % _fired)
_smoke = open(os.path.join(HERE, "..", ".github", "smoke-test.sh"), encoding="utf-8").read()
_pat = re.search(r'\[\[ "\$status" == ([^]]+) \]\] \|\| fail "bb-health should', _smoke).group(1)
ok(subprocess.run(["bash", "-c", 'status="$1"; [[ "$status" == %s ]]' % _pat, "x", _line]).returncode == 0,
   "the image's smoke test accepts it")

for _name in ("STATUS_HTML", "INDEX_HTML"):
    ok(re.search(r'<div [^>]*id="setup"[^>]* hidden>', getattr(bbweb, _name)) and "showSetup(" in getattr(bbweb, _name),
       "%s has the sign-in panel, hidden until it is needed" % _name)
if shutil.which("node"):
    _said = _js(bbweb.STATUS_HTML, ["esc", "setupHtml"],
                "return ['installing', 'sign_in', 'closed', '<b>'].map(function(s){ return setupHtml({stage: s}); });")
    ok(len(set(_said)) == 4 and all('href="/?tab=desktop" target="_top"' in s for s in _said),
       "each stage has its own words and a link to the desktop: %r" % (_said,))
    ok("<b>" not in _said[3], "and nothing from the payload reaches the page as it is")
    ok(_js(bbweb.STATUS_HTML, ["setupPending"],
           "return [null, undefined, {signed_in: true}, {signed_in: false}].map(setupPending);")
       == [False, False, False, True], "a payload without the field is not taken for a missing sign-in")
    ok(_js(bbweb.TOOLS_HTML, ["cls"], "return ['OK', %s, 'OKAY'].map(cls);" % json.dumps(_line)) == ["ok", "ok", "heading"],
       "the Tools tab colours the longer OK as an OK")
ok(set(bbdata.SETUP_LINES) == {"installing", "sign_in", "closed"}, "the terminal monitor has a line for each stage but the last")

# ---- asking for the installer again -----------------------------------------------------
# The page only leaves a file for startapp.sh, and must refuse where that would do
# nothing. What startapp.sh then does is in test-installer.sh.
import stat
import bbinstaller

_asked = os.path.join(FIX, "installer-request")
_kept = [(bbinstaller, "REQUEST", bbinstaller.REQUEST), (bbdata, "setup_state", bbdata.setup_state)]
_startapp = open(os.path.join(HERE, "..", "rootfs", "startapp.sh"), encoding="utf-8").read()
ok('installer_request="%s"\n' % bbinstaller.REQUEST in _startapp, "startapp.sh looks for the request where the page leaves it")
ok('client_launched="%s"\n' % bbdata.CLIENT_LAUNCHED in _startapp, "and the page looks for the launched client where startapp.sh marks it")
_srv = bbweb.ThreadingHTTPServer(("127.0.0.1", 0), bbweb.Handler)
threading.Thread(target=_srv.serve_forever, daemon=True).start()


def _installer(method="POST", path="/manage/installer", header=True):
    c = http.client.HTTPConnection("127.0.0.1", _srv.server_address[1], timeout=10)
    try:
        c.request(method, path, "{}" if method == "POST" else None, {"X-Requested-With": "bb64"} if header else {})
        r = c.getresponse()
        return r.status, json.loads(r.read() or b"{}")
    finally:
        c.close()


_err, sys.stderr = sys.stderr, io.StringIO()
try:
    bbinstaller.REQUEST = _asked
    _now_at = lambda stage: setattr(bbdata, "setup_state", lambda: {"signed_in": stage == "signed_in", "stage": stage})
    for _st, _word in (("signed_in", "already signed in"), ("sign_in", "already open")):
        _now_at(_st)
        _got = _installer()
        ok(_got[0] == 409 and _word in _got[1].get("error", "") and not os.path.lexists(_asked),
           "%s: refused in plain words, and nothing is left: %r" % (_st, _got))
    ok(_installer("GET")[1]["setup"]["stage"] == "sign_in", "the Tools tab gets the stage as it is now")
    _now_at("closed")
    ok(_installer(header=False)[0] == 403 and not os.path.lexists(_asked), "a post from another site leaves nothing")
    for _path in ("/manage/tools/installer", "/api/v1/tools/installer", "/api/v1/installer"):
        ok(_installer(path=_path)[0] in (401, 404) and not os.path.lexists(_asked), "it is not to be had at %s" % _path)
    ok("installer" not in bbtools.TOOLS, "nor is it one of the tools")
    for _st in ("closed", "installing"):
        _now_at(_st)
        _got = _installer()
        _is_file = os.path.lexists(_asked) and os.lstat(_asked)
        ok(_got[0] == 202 and _got[1]["detail"] and _is_file and stat.S_ISREG(_is_file.st_mode)
           and stat.S_IMODE(_is_file.st_mode) == 0o600 and _is_file.st_size == 0, "%s: the request is left: %r" % (_st, _got))
        ok(_installer()[0] == 202 and os.lstat(_asked).st_ino == _is_file.st_ino, "%s: and asking twice leaves the one" % _st)
        os.remove(_asked)
    _other = os.path.join(FIX, "not-the-request")
    for _there in (True, False):
        if _there:
            with open(_other, "w") as fh:
                fh.write("keep")
        os.symlink(_other, _asked)
        ok(_installer()[0] == 202 and not os.path.islink(_asked) and os.path.isfile(_asked),
           "a link in its place is replaced by a file")
        ok((open(_other).read() == "keep") if _there else not os.path.exists(_other), "and what it points to is left alone")
        os.remove(_asked)
        if _there:
            os.remove(_other)
    os.mkdir(_asked)
    _got = _installer()
    ok(_got[0] == 500 and "Restart the container" in _got[1].get("error", "") and "Errno" not in _got[1]["error"],
       "a request that cannot be left is an error in plain words that says what to do: %r" % (_got,))
    ok("Errno" in sys.stderr.getvalue(), "and the reason is in the container log")
    os.rmdir(_asked)
finally:
    sys.stderr = _err
    for _mod, _n, _v in _kept:
        setattr(_mod, _n, _v)
    _srv.shutdown(); _srv.server_close()

for _name in ("STATUS_HTML", "INDEX_HTML", "TOOLS_HTML"):
    _page = getattr(bbweb, _name)
    ok(len(re.findall(r"^function post\(", _page, re.M)) == 1 and "post('manage/installer')" in _page and 'id="setup"' in _page,
       "%s can ask for it, through its post()" % _name)
# The same words stand there for a first download, which is tried again by itself,
# and for one asked for on the page, which is not.
ok("minutes apart" not in bbweb.SETUP_JS and "tried again" not in bbweb.SETUP_JS,
   "the panel does not promise that a failed download is tried again")
if shutil.which("node"):
    _buttons = _js(bbweb.TOOLS_HTML, ["esc", "setupHtml"],
                   "return ['installing', 'sign_in', 'closed'].map(function(s){"
                   " return (setupHtml({stage: s}).match(/id=\"setup-run\">([^<]*)</) || [])[1] || null; });")
    ok(_buttons == ["Try the download now", None, "Run the installer again"], "the button goes by the stage: %r" % _buttons)
    _press = """
      var said = {}, btn = {disabled: false}, out = [];
      document = {getElementById: function(){ return said; }}; setTimeout = function(f, ms){ out.push(ms); };
      post = function(url){ return {then: function(good, bad){ %s; out.push(url, said.textContent, btn.disabled); }}; };
      askInstaller(btn); return out;"""
    ok(_js(bbweb.TOOLS_HTML, ["askInstaller"], _press % "good({detail: 'Asked.'})") == [10000, "manage/installer", "Asked.", True],
       "pressing it shows the answer, and it cannot be pressed twice in a row")
    ok(_js(bbweb.TOOLS_HTML, ["askInstaller"], _press % "bad(new Error('No.'))") == ["manage/installer", "No.", False],
       "a refusal is shown, and the button works again")
# ---- uploaded per day ----------------------------------------------------------------
# Data sent by local day, followed through logs that are too long to read again
# on every poll and are used again a month later.
_UP = os.path.join(FIX, "uploads")
_UPLOG = os.path.join(_UP, "bztransmit")
os.makedirs(_UPLOG)
_up_kept = {n: getattr(bbdata, n) for n in ("LOGDIR", "UPLOADS", "UPLOADS_OWNER", "UPLOADS_CHUNK", "_uploads", "_write_whole")}
_tz_kept = os.environ.get("TZ")
_UP_NOW = calendar.timegm((2026, 9, 9, 12, 0, 0, 0, 0, 0))


def _upstamp(at):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(at))


def _upline(at, size, how="very successful first_attempt"):
    return ("%s - Leaving bztrans_thread_push - %s, which_threadStr=03 elapsedSec=2, "
            "numBytes=%d bytes (1 MBytes), kBitsPerSec=1000\n" % (_upstamp(at), how, size))


def _uplog(day, text, at, mode="w"):
    """Write to the log for that day of the month, last changed at `at`."""
    p = os.path.join(_UPLOG, "bztransmit%02d.log" % day)
    with open(p, mode, newline="") as fh:
        fh.write(text)
    os.utime(p, (at, at))


def _uprestart():
    bbdata._uploads = bbdata._new_uploads()


def _upwipe(zone="UTC"):
    shutil.rmtree(_UPLOG)
    os.makedirs(_UPLOG)
    if os.path.exists(bbdata.UPLOADS):
        os.unlink(bbdata.UPLOADS)
    os.environ["TZ"] = zone
    time.tzset()
    _uprestart()


def _updays(got):
    return [(r["day"][6:], r["bytes"], r["partial"]) for r in got["days"]]


try:
    bbdata.LOGDIR, bbdata.UPLOADS, bbdata.UPLOADS_OWNER = _UPLOG, os.path.join(_UP, "record"), True
    _upwipe()
    ok(bbdata.uploaded(_UP_NOW) is None, "no log is no reading")
    _d8 = _UP_NOW - 86400
    _uplog(6, _upstamp(_d8 - 2 * 86400) + " - pass started\n" + _upline(_d8 - 2 * 86400, 500), _d8 - 2 * 86400)
    _uplog(8, _upstamp(_d8) + " - nothing to do\n", _d8)
    _uplog(9, _upline(_UP_NOW - 60, 1000) + _upline(_UP_NOW - 50, 7000, "failed, will retry") + _upline(_UP_NOW - 40, 30), _UP_NOW)
    _got = bbdata.uploaded(_UP_NOW)
    ok(_updays(_got)[-4:] == [("06", 500, True), ("07", None, False), ("08", 0, False), ("09", 1030, False)],
       "each day's pushes, a failed one left out, no reading apart from nothing sent, the first day in part: %r" % _updays(_got))
    ok(_got["total_bytes"] == 1530 and (_got["average_bytes"], _got["average_days"]) == (0, 1),
       "the average is over whole days before today")
    ok(_got["last_at"] == _UP_NOW - 40, "the last push is given")
    # A restart between two saves reads on from the save, neither losing nor repeating.
    _uplog(9, _upline(_UP_NOW + 2, 100), _UP_NOW + 2, "a")
    bbdata._uploads["saved"] = 0
    ok(bbdata.uploaded(_UP_NOW + 2)["today_bytes"] == 1130 and bbdata._uploads_file()["days"]["20260909"] == 1130,
       "a new line is added, and saved")
    _uplog(9, _upline(_UP_NOW + 3, 0), _UP_NOW + 3, "a")
    bbdata.uploaded(_UP_NOW + 3)                      # read, and lost with the process before a save
    _uprestart()
    _uplog(9, _upline(_UP_NOW + 4, 100), _UP_NOW + 4, "a")
    ok(bbdata.uploaded(_UP_NOW + 4)["today_bytes"] == 1230, "and counted once after a restart that came before a save")
    _uprestart()
    ok(bbdata.uploaded(_UP_NOW + 4)["today_bytes"] == 1230, "and after one more")
    _half = _upline(_UP_NOW + 5, 4)
    _uplog(9, _half[:60], _UP_NOW + 5, "a")
    _mid = bbdata.uploaded(_UP_NOW + 5)["today_bytes"]
    _uplog(9, _half[60:], _UP_NOW + 6, "a")
    ok((_mid, bbdata.uploaded(_UP_NOW + 6)["today_bytes"]) == (1230, 1234), "a line half written waits for its other half")
    # The other monitor, open at the same time, only reads the record.
    bbdata._uploads["saved"] = 0
    bbdata.uploaded(_UP_NOW + 8)
    _owner, bbdata.UPLOADS_OWNER = bbdata._uploads, False
    _stamp = os.stat(bbdata.UPLOADS).st_mtime_ns
    ok(bbdata.uploaded(_UP_NOW + 9)["today_bytes"] == 1234 and os.stat(bbdata.UPLOADS).st_mtime_ns == _stamp
       and bbdata._uploads is _owner, "bb-monitor shows the same figure and writes nothing")
    ok(bbdata.uploaded(_UP_NOW + 9 + bbdata.UPLOADS_STALE) is None, "and shows none from a record nobody keeps up")
    bbdata.UPLOADS_OWNER = True
    _saves = []
    bbdata._write_whole = lambda path, text: _saves.append(path)
    for _i in range(60):
        _uplog(9, _upline(_UP_NOW + 10 + _i, 1), _UP_NOW + 10 + _i, "a")
        bbdata.uploaded(_UP_NOW + 10 + _i)
    bbdata._write_whole = _up_kept["_write_whole"]
    ok(len(_saves) == 1, "a busy minute writes the record once: %d" % len(_saves))
    ok(os.path.getsize(bbdata.UPLOADS) < 4096, "and it is small")

    # The same file name a month later, longer than it was.
    _month = _UP_NOW + 30 * 86400
    _uplog(9, _upline(_month, 5) + (_upstamp(_month) + " - other line\n") * 500, _month)
    _was = bbdata._uploads["logs"].get("bztransmit09.log")
    _uprestart()
    _got = bbdata.uploaded(_month)
    ok(_got["today_bytes"] == 5 and _was[0] < os.path.getsize(_UPLOG + "/bztransmit09.log"),
       "a log used again is read from its start, though it is past the old offset: %r" % _got["today_bytes"])
    _uplog(9, _upline(_month + 1, 9), _month + 1)
    ok(bbdata.uploaded(_month + 1)["today_bytes"] == 14, "and so is one that got shorter")

    # Shorter, but it begins as it did: a power cut took its end.
    _upwipe()
    _uplog(9, "".join(_upline(_UP_NOW - 100 + _i, 1) for _i in range(20)), _UP_NOW)
    bbdata.uploaded(_UP_NOW)
    os.truncate(_UPLOG + "/bztransmit09.log", os.path.getsize(_UPLOG + "/bztransmit09.log") - 200)
    os.utime(_UPLOG + "/bztransmit09.log", (_UP_NOW + 1, _UP_NOW + 1))     # truncate() dates it today
    ok(bbdata.uploaded(_UP_NOW + 2)["today_bytes"] == 20, "a log that lost its end is not counted again")
    _uplog(9, _upline(_UP_NOW + 4, 100), _UP_NOW + 4, "a")
    ok(bbdata.uploaded(_UP_NOW + 4)["today_bytes"] == 120, "and what is added to it is")
    _uplog(9, _upline(_UP_NOW + 6, 7), _UP_NOW + 6)
    ok(bbdata.uploaded(_UP_NOW + 6)["today_bytes"] == 127, "one shorter than its fingerprint is a new log")

    # A log that is not there for a while, with a restart in between, and a record
    # saved before the time of each log was in it.
    _upwipe()
    _uplog(8, _upline(_d8, 40), _d8)
    _uplog(9, _upline(_UP_NOW, 100), _UP_NOW)
    bbdata.uploaded(_UP_NOW)
    _gone = _UPLOG + "/bztransmit09.log"
    for _i, _old in ((2, False), (4, True)):
        os.rename(_gone, _gone + ".away")
        bbdata._uploads["saved"] = 0
        bbdata.uploaded(_UP_NOW + _i)
        if _old:
            with open(bbdata.UPLOADS) as fh:
                _rec = json.load(fh)
            _rec["logs"] = {_k: _v[:3] for _k, _v in _rec["logs"].items()}
            with open(bbdata.UPLOADS, "w") as fh:
                json.dump(_rec, fh)
        _uprestart()
        bbdata.uploaded(_UP_NOW + _i)
        os.rename(_gone + ".away", _gone)
        ok(bbdata.uploaded(_UP_NOW + _i + 1)["today_bytes"] == 100,
           "a log missing for a while is counted once%s" % (", from an older record too" if _old else ""))
    shutil.rmtree(_UPLOG)
    os.makedirs(_UPLOG)
    bbdata._uploads["logs"].update({"x%02d.log" % _i: [1, 1, 1, _UP_NOW - _i] for _i in range(50)})
    bbdata.uploaded(_UP_NOW + 6)
    ok(len(bbdata._uploads["logs"]) == bbdata.UPLOADS_GONE and "x49.log" not in bbdata._uploads["logs"],
       "only so many missing logs are kept, the newest")
    for _i in range(1, 9):
        _uplog(9 + _i, _upline(_UP_NOW + _i * 86400, 1), _UP_NOW + _i * 86400)
        bbdata.uploaded(_UP_NOW + _i * 86400)
    ok(sorted(bbdata._uploads["logs"]) == ["bztransmit%d.log" % _i for _i in range(10, 18)],
       "and none once its days have left the record: %r" % sorted(bbdata._uploads["logs"]))

    # A clock that was ten days ahead, and is put right.
    _upwipe()
    _uplog(9, _upline(_UP_NOW - 60, 100), _UP_NOW)
    bbdata.uploaded(_UP_NOW)
    _ahead = _UP_NOW + 10 * 86400
    for _i in range(3):
        _uplog(19 + _i, _upline(_ahead + _i * 86400, 5), _ahead + _i * 86400)
        bbdata.uploaded(_ahead + _i * 86400)
    _got = bbdata.uploaded(_UP_NOW + 60)
    ok((_got["last_at"], _got["today_bytes"], sorted(bbdata._uploads["days"])) == (_UP_NOW - 60, 100, ["20260909"]),
       "a push and days in the future are dropped, and real days stay: %r" % _got)
    _uplog(9, _upline(_UP_NOW + 90, 7), _UP_NOW + 90, "a")
    _got = bbdata.uploaded(_UP_NOW + 90)
    ok((_got["last_at"], _got["today_bytes"]) == (_UP_NOW + 90, 107), "the next push is the last one again: %r" % _got)
    _upwipe()
    _uplog(19, _upline(_ahead, 5), _ahead)
    bbdata.uploaded(_ahead)
    ok(bbdata.uploaded(_UP_NOW) is None, "a record that began in the future is no reading")
    _uplog(9, _upline(_UP_NOW + 2, 7), _UP_NOW + 2)
    ok(_updays(bbdata.uploaded(_UP_NOW + 2))[-1] == ("09", 7, True), "and begins again with the next line")

    # A clock that is behind for a poll, as when a host starts before its time is set.
    for _behind in (4 * 3600, 3 * 86400, 400 * 86400):
        _upwipe()
        for _i in range(3):
            _uplog(7 + _i, _upline(_UP_NOW - (2 - _i) * 86400, 100), _UP_NOW - (2 - _i) * 86400)
        _was = bbdata.uploaded(_UP_NOW)
        bbdata.uploaded(_UP_NOW - _behind)
        ok(bbdata.uploaded(_UP_NOW + 2) == _was and _was["total_bytes"] == 300,
           "a clock %d hours behind for a poll loses no day" % (_behind // 3600))

    # Stamps are UTC and days are local, in a zone either side of it.
    for _zone, _want in (("XXX-05:30", [("08", 1, True), ("09", 2, False)]), ("XXX+07", [("08", 3, True), ("09", None, False)])):
        _upwipe(_zone)
        _uplog(8, _upline(calendar.timegm((2026, 9, 8, 18, 0, 0)), 1) + _upline(calendar.timegm((2026, 9, 8, 18, 45, 0)), 2),
               calendar.timegm((2026, 9, 8, 18, 45, 0)))
        _got = _updays(bbdata.uploaded(_UP_NOW))[-2:]
        ok(_got == _want, "a push belongs to the local day, zone %s: %r" % (_zone, _got))

    # A long log is read a piece at a time.
    _upwipe()
    bbdata.UPLOADS_CHUNK = 4096
    _uplog(9, "x" * 9000 + "\n" + "".join(_upline(_UP_NOW - 200 + _i, 1) for _i in range(100)), _UP_NOW)
    _read, _size = [], os.path.getsize(_UPLOG + "/bztransmit09.log")
    while len(_read) < 20 and (not _read or bbdata._uploads["behind"]):
        _got = bbdata.uploaded(_UP_NOW)
        _read.append(bbdata._uploads["logs"]["bztransmit09.log"][0])
        if len(_read) == 5:
            ok(_got["catching_up"] and _got["days"][-1]["partial"], "a day still being read is marked as partly seen")
    ok(max(b - a for a, b in zip([0] + _read, _read)) <= 4096 and _read[-1] == _size,
       "no poll reads more than its share, and a line longer than that does not stop it: %r" % _read[:3])
    ok(bbdata.uploaded(_UP_NOW)["today_bytes"] == 100 and not bbdata.uploaded(_UP_NOW)["catching_up"], "and all of it is counted")
    for _bad in ("", "{", "[]", '{"days": {"20260909": "x"}}', '{"at": 1, "days": [], "logs": {}}'):
        with open(bbdata.UPLOADS, "w") as fh:
            fh.write(_bad)
        ok(bbdata._uploads_file() is None, "a spoiled record is read as none: %r" % _bad)

    _u = {"days": [{"day": "202609%02d" % (3 + i), "bytes": None if i == 2 else i << 30, "partial": i == 1} for i in range(7)],
          "total_bytes": 19 << 30, "average_bytes": 3 << 30, "average_days": 4, "catching_up": False,
          "last_at": int(time.time()) - 4 * 3600 - 630}
    _words = bbweb.uploaded_words(_u)
    ok([r["label"] for r in _words["days"][:3]] == ["Today", "Yesterday", "Mon 07 Sep"], "the pages name the days, newest first")
    if shutil.which("node"):
        _html = _js(bbweb.INDEX_HTML, ["esc", "sentHtml"], "return sentHtml(%s);" % json.dumps(_words))
        ok("Uploaded: 6.0 GB today, 5.0 GB yesterday, 19.0 GB in 7 days" in _html and "Sat 05 Sep: no reading" in _html
           and "Fri 04 Sep: 1.0 GB (partly seen)" in _html, "the Monitor shows them: %s" % _html)
        _html = _js(bbweb.STATUS_HTML, ["esc", "renderUploaded"],
                    "var el = {}; var document = {getElementById: function(){ return el; }}; "
                    "eval(renderUploaded.toString() + ';renderUploaded(%s)'); return el.innerHTML;" % json.dumps(_words))
        ok("no reading" in _html and "4h 10m ago" in _html and "3.0 GB, over the 4 whole days" in _html, "and the Status tab: %s" % _html)
finally:
    for _n, _v in _up_kept.items():
        setattr(bbdata, _n, _v)
    if _tz_kept is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = _tz_kept
    time.tzset()

# ---- nothing uploaded for three hours --------------------------------------------------
_no_kept = {n: getattr(bbdata, n) for n in ("LOGDIR", "UPLOADS", "UPLOADS_OWNER", "UPLOADS_CHUNK", "_uploads", "signed_in",
                                            "_container_id", "_recent")}
_no_cache, _no_store = bbconfig._cache, bbdismiss.STORE
_H = 3600


def _client_says(schedule="continuously", **more):
    raw = dict(_client_raw, **{"/settings": {"backup_schedule_type": schedule},
                               "/backup/license": {"status": "billing_active", "renewal_failure": "none"},
                               "/backup/status": {"safety_freeze": "not_frozen"}})
    raw.update(more)
    bbconfig._cache = dict(_no_cache, data=dict(bbconfig._shape(raw), ok=True, at=0, error=None))


def _wait(at, kinds=(), moving=False, gap=False, **o):
    """What one poll says at that time, with a backup that ought to be uploading
    except for what is given. The polls since the last one are taken as made,
    unless there was a gap in them."""
    base = {"backup": {"total": 100, "done": 50}, "pause": {"paused": False}, "scan": None, "inherit": None,
            "state": "Transmitting"}
    if bbdata._uploads["loaded"] and not gap:
        bbdata._uploads["saved"] = at - bbdata.UPLOADS_BEAT - 1
    bbdata.uploaded(at)
    return bbdata.no_upload_since(dict(base, **o), set(kinds), moving, at)


def _started(at=_UP_NOW, push=None):
    """A container that starts at `at`, with nothing on record but one push."""
    _upwipe()
    _client_says()
    if push:
        _uplog(9, _upline(push, 10), push)
    _wait(at)


try:
    bbdata.LOGDIR, bbdata.UPLOADS, bbdata.UPLOADS_OWNER = _UPLOG, os.path.join(_UP, "record"), True
    bbdata.signed_in, bbdata._container_id, bbdata._recent = lambda: True, lambda: "1", []
    bbdismiss.STORE, bbdismiss._cache = os.path.join(_UP, "dismissed.json"), None

    _started(push=_UP_NOW - 9 * _H)
    ok(_wait(_UP_NOW + 3 * _H - 1) is None, "nothing for twelve hours is no warning in a container up for less than three")
    ok(_wait(_UP_NOW + 3 * _H) == _UP_NOW, "and is one after three")
    _k1 = [bbdismiss.health_key("noupload", _wait(_UP_NOW + _i * _H)) for _i in (3, 4, 30)]
    ok(len(set(_k1)) == 1, "the key does not change as the hours go by: %r" % _k1)
    _uplog(9, _upline(_UP_NOW + 31 * _H, 0).replace(" numBytes=0 bytes (1 MBytes),", ""), _UP_NOW + 31 * _H, "a")
    ok(_wait(_UP_NOW + 31 * _H) is None, "a push of any size ends it")
    ok(_wait(_UP_NOW + 34 * _H) == _UP_NOW + 31 * _H, "and the next wait is counted from that push")

    # What explains the wait, each held for four hours and then over.
    _expired = {"/backup/license": {"status": "expires_20200101000000", "renewal_failure": "none"}}
    _failed = {"/backup/license": {"status": "billing_active", "renewal_failure": "card_declined"}}
    for _what, _o, _says in (
            ("a pause", {"pause": {"paused": True}}, {}), ("a scan", {"scan": {"pct": 1}}, {}),
            ("file lists being made", {"state": "Producing file lists"}, {}), ("an inherit", {"inherit": {"stage": "x"}}, {}),
            ("a backup that has caught up", {"backup": {"total": 100, "done": 99}}, {}),
            ("a safety freeze", {"kinds": ["frozen"]}, {}), ("passes losing their lock", {"kinds": ["lostlock"]}, {}),
            ("bytes still going out", {"moving": True}, {}),
            ("a schedule of once a day", {}, {"schedule": "once_per_day"}),
            ("a freeze only the client reports", {}, {"/backup/status": {"safety_freeze": "frozen"}}),
            ("an expired licence", {}, _expired), ("a failed renewal", {}, _failed)):
        _started()
        _client_says(**_says)
        _during = [_wait(_UP_NOW + _i * 600, **_o) for _i in range(25)]
        _client_says()
        _end = _UP_NOW + 24 * 600
        ok(_during == [None] * 25 and _wait(_end + 3 * _H - 1) is None and _wait(_end + 3 * _H) == _end,
           "%s is no warning, and the three hours start again after it" % _what)
    _started()
    bbdata.signed_in = lambda: False
    _during = _wait(_UP_NOW + 4 * _H)
    bbdata.signed_in = lambda: True
    ok(_during is None and _wait(_UP_NOW + 5 * _H) is None and _wait(_UP_NOW + 7 * _H) == _UP_NOW + 4 * _H, "nor is it before the sign-in")
    # A window of quiet hours that is skipped, or that a person started the backup in.
    _ql, bbquiet.load = bbquiet.load, lambda: {"enabled": True, "windows": [{"days": list(range(7)), "start": "00:00", "end": "23:59"}]}
    _started()
    ok(_wait(_UP_NOW + 3 * _H) == _UP_NOW, "a window that does not pause the backup does not explain the wait")
    bbquiet.load = _ql
    _started()
    bbdata._recent = [{"id": 7, "dedup": True}]
    _wait(_UP_NOW + 2 * _H)
    ok(_wait(_UP_NOW + 4 * _H) is None and _wait(_UP_NOW + 5 * _H), "a file checked and already held starts it again, once")
    bbdata._recent = []

    # A reading that is missing gives no warning, and does not start the wait again.
    _started()
    ok(_wait(_UP_NOW + 4 * _H, backup=None) is None and _wait(_UP_NOW + 4 * _H, backup={"total": 0, "done": 0}) is None,
       "no totals, no warning")
    ok(_wait(_UP_NOW + 4 * _H + 2) == _UP_NOW, "and the wait stands once they are back")
    ok(_wait(_UP_NOW + 4 * _H + 4, backup=None) == _UP_NOW, "nor does a gap in them take a warning away")
    _started()
    bbconfig._cache = dict(_no_cache, data=None)
    bbdata._uploads["schedule"] = None
    ok(_wait(_UP_NOW + 9 * _H) is None, "a schedule never read is no warning")
    _client_says()
    ok(_wait(_UP_NOW + 9 * _H + 2) == _UP_NOW, "and the wait stands once it is read")

    # A restart of the monitor alone, and of the container.
    _started()
    ok(_wait(_UP_NOW + 4 * _H) == _UP_NOW, "a wait to restart in")
    _uprestart()
    bbconfig._cache = dict(_no_cache, data=None)
    ok(_wait(_UP_NOW + 4 * _H + 60) == _UP_NOW, "the monitor's restart keeps the warning and its key, before the client is read")
    bbdata.UPLOADS_OWNER = False
    ok(_wait(_UP_NOW + 4 * _H + 70) == _UP_NOW and _wait(_UP_NOW + 5 * _H) is None, "bb-monitor shows it, from a record that is kept up")
    bbdata.UPLOADS_OWNER = True
    _uprestart()
    ok(_wait(_UP_NOW + 9 * _H) is None, "a monitor away for hours starts the wait again")
    _client_says()
    ok(_wait(_UP_NOW + 13 * _H) == _UP_NOW + 9 * _H, "and warns three hours on")
    _uprestart()
    bbdata._container_id = lambda: "2"
    ok(_wait(_UP_NOW + 13 * _H + 60) is None, "a restart of the container starts it again at once")

    # A push dated by a clock that was ahead does not hold the warning back for ever.
    _started()
    _uplog(9, _upline(_UP_NOW + 40 * _H, 1), _UP_NOW + 40 * _H)
    ok(_wait(_UP_NOW + 40 * _H) is None and _wait(_UP_NOW + 60) is None and _wait(_UP_NOW + 60 + 3 * _H) == _UP_NOW + 60,
       "the warning is raised three hours after the clock is put right")

    # Nor does one that was behind, or a host that slept, raise it at once.
    for _first, _what in ((_UP_NOW - 4 * _H, "a clock put forward"), (_UP_NOW, "a host asleep for hours")):
        _started(_first)
        ok(_wait(_first) is None and _wait(_first + 4 * _H + 60, gap=True) is None, "%s starts the wait again" % _what)
        ok(_wait(_first + 7 * _H + 60) == _first + 4 * _H + 60, "and the warning comes three hours after that")

    # While old logs are read in, the last push found is an old one.
    _started()
    bbdata.UPLOADS_CHUNK = 4096
    _uplog(9, "".join(_upline(_UP_NOW + _i * 100, 1) for _i in range(145)), _UP_NOW + 4 * _H)
    bbdata._uploads.update(since=_UP_NOW - 1)
    _during = []
    while not _during or bbdata._uploads["behind"]:
        _during.append(_wait(_UP_NOW + 4 * _H + 1))
    ok(len(_during) > 3 and set(_during) == {None}, "no warning from a log only read in part: %r" % _during)
    bbdata.UPLOADS_CHUNK = _no_kept["UPLOADS_CHUNK"]

    # Through health(), the page, the dismissal and the switch that hides it.
    _began = int(time.time()) - 5 * _H - 60
    _found = [t for k, t in bbdata.health(None, lambda kinds: _began) if k == "noupload"]
    ok(_found == ["Nothing has been uploaded in the last 5 hours, and files are still waiting"], "the warning says how long: %r" % _found)
    ok("noupload" not in dict(bbdata.health()), "and is not raised by itself")
    _entry = lambda since: [h for h in bbweb.health_entries([("noupload", "x")], since) if h["kind"] == "noupload"][0]
    ok(_entry(5)["key"] == "noupload:5" and not _entry(5)["dismissed"], "its key names the wait")
    bbdismiss.dismiss("noupload:5", "x")
    ok(_entry(5)["dismissed"] and not _entry(6)["dismissed"], "a dismissal covers one wait and not the next")
    _snap = {"health": [_entry(5), _entry(6)]}
    bbdismiss.dismiss("noupload:6", "x")
    ok(bbsettings.export()["sections"]["warnings"]["dismissed"] == {}, "a dismissed wait is not exported")
    _own = bbsettings.export()
    ok([r["state"] for r in bbsettings.preview(_own)["sections"] if r["section"] == "warnings"] == ["same"],
       "and the preview has nothing to say about it")
    bbsettings.import_(_own, None, ["warnings"])
    ok("noupload:6" in bbdismiss.load()["keys"], "and importing that file does not bring its warning back")
    _own["sections"]["warnings"]["dismissed"] = {"noupload:7": {"at": 1, "text": "x"}}
    bbsettings.import_(_own, None, ["warnings"])
    ok(list(bbdismiss.load()["keys"]) == ["noupload:6"], "nor does a file bring in a wait from another container")
    ok([h["dismissed"] for h in bbweb.fresh_dismissals(_snap)["health"]] == [False, True] and
       [r["key"] for r in bbdismiss.listing()] == ["noupload:6"], "and only the newest is kept")
    bbdismiss.reset()
    bbdismiss.set_hidden(["noupload"])
    ok(_entry(7)["hidden"] and _entry(7)["dismissed"] and bbweb.fresh_dismissals(_snap)["health"][0]["hidden"],
       "hiding the kind hides every wait")
    bbdismiss.set_hidden([])

    # The notification.
    ok(bbnotify.default()["events"]["noupload"] is False and bbnotify.default()["events"]["stale"] is True,
       "the notification is off unless it is turned on")
    _conf_kept = bbnotify.CONF
    bbnotify.CONF = os.path.join(_UP, "notify.json")
    with open(bbnotify.CONF, "w") as fh:
        json.dump({"endpoints": [], "events": {"stale": True, "stalled": True}}, fh)
    ok(bbnotify.load()["events"]["noupload"] is False, "also for settings saved before it existed")
    ok(bbnotify.validate({"events": {"noupload": True}})["events"]["noupload"] is True, "and it can be turned on")
    bbnotify.CONF = _conf_kept
    _nc_kept, NCONF = NCONF, dict(NCONF, events=dict(NCONF["events"], noupload=True, stalled=True))
    _q = lambda n: {"health": [{"kind": "noupload", "key": "noupload:%d" % n}]}
    _titles = lambda *seen: [[t for t, _ in g] for g in _events(*seen)]
    _said = _events((_q(5), "OK", 1), (_q(5), "OK", 1), ({}, "OK", 1), (_q(9), "OK", 1))
    ok([len(g) for g in _said] == [1, 0, 1, 1] and "three hours" in _said[0][0][1]
       and _said[2][0][1].startswith("The wait has ended. ") and "another warning" in _said[2][0][1],
       "it is sent once a wait, and once when that ends: %r" % _said)
    _stall = (({}, "HANG 25 min", 1, _UP_NOW), (_q(5), "HANG 180 min", 1, _UP_NOW + 3 * _H), (_q(5), "OK", 1, _UP_NOW + 4 * _H),
              (_q(5), "OK", 1, _UP_NOW + 7 * _H - 1))
    _got = _titles(*_stall, (_q(5), "OK", 1, _UP_NOW + 7 * _H), (_q(5), "OK", 1, _UP_NOW + 9 * _H))
    ok(_got == [["Backup stalled"], [], ["Backup stalled cleared"], [], ["Nothing uploaded for three hours"], []],
       "a stall being reported holds it back, and for three hours after it clears: %r" % _got)
    _got = _titles(*_stall, ({}, "OK", 1, _UP_NOW + 7 * _H), (_q(9), "OK", 1, _UP_NOW + 10 * _H))
    ok(_got[4:] == [[], ["Nothing uploaded for three hours"]], "a wait that ended in that time is never sent: %r" % _got)
    # What the version before this one left, with the wait marked as covered.
    _titles()
    _old = dict(bbnotify._state_load()["conditions"], stalled=False, noupload=False, noupload_covered=5)
    _old.pop("stall_cleared", None)
    with open(bbnotify.STATE, "w") as fh:
        json.dump({"conditions": _old}, fh)
    bbnotify._state_mem.clear()
    _got = [t for _, t, _ in bbnotify.observe(dict(_api(False), **_q(5)), NCONF, deliver=lambda *a: None)]
    ok(_got == ["Nothing uploaded for three hours"], "an older state file loads: %r" % _got)
    _got = _titles((_q(5), "OK", 1), (_q(5), "HANG 25 min", 1), (_q(5), "OK", 1), ({}, "OK", 1))
    ok(_got == [["Nothing uploaded for three hours"], ["Backup stalled"], ["Backup stalled cleared"],
                ["Nothing uploaded for three hours cleared"]], "one sent before the stall is not taken back by it: %r" % _got)
    NCONF = _nc_kept
    bbnotify._state_mem.clear()
finally:
    for _n, _v in _no_kept.items():
        setattr(bbdata, _n, _v)
    bbconfig._cache, bbdismiss.STORE, bbdismiss._cache = _no_cache, _no_store, None

# Through gather(): the bytes going out count only while a push runs.
_no_args = []
_no_real, bbdata.no_upload_since = bbdata.no_upload_since, lambda o, kinds, moving, now: _no_args.append(
    (moving, "uploaded" in o, "inherit" in o, "scan" in o, "pause" in o)) or (_now_s - 4 * 3600)
_kept_time, _kept_text, _log = _clock[0], _log, []
try:
    for _slot_now in (("D:\\a.bin", "s"), None):
        _fresh()
        _prev = None
        for _i in range(8):
            _got = _gather(_slot_now, prev=_prev, tx=_i * 2 * _MB)
            _prev = _got["_tx"]
    ok(_no_args[7] == (True,) * 5 and _no_args[15] == (False,) + (True,) * 4, "a poll hands over all it needs: %r" % _no_args[7::8])
    ok(_got["noupload_since"] == _now_s - 4 * 3600 and any(k == "noupload" for k, _ in _got["health"]), "and the warning is in its health list")
finally:
    bbdata.no_upload_since = _no_real
    _fresh()
    _clock[0], _log = _kept_time, _kept_text

# And the whole way, with the real verdict on what a poll really hands over.
_no_kept = {n: getattr(bbdata, n) for n in ("LOGDIR", "UPLOADS", "UPLOADS_OWNER", "_uploads", "signed_in",
                                            "FLISTS", "PAUSEINFO", "scan_progress")}
_kept_time, _kept_text, _log = _clock[0], _log, []
try:
    _fresh()
    bbdata.LOGDIR, bbdata.UPLOADS, bbdata.UPLOADS_OWNER = _UPLOG, os.path.join(_UP, "record"), True
    bbdata.signed_in = lambda: True
    bbdata.PAUSEINFO, bbdata.FLISTS = os.path.join(FIX, "no-pause.xml"), os.path.join(FIX, "no-lists")
    os.makedirs(bbdata.FLISTS, exist_ok=True)
    _upwipe()
    _client_says()
    _warned = lambda: "noupload" in dict(_gather()["health"])

    def _waited():
        bbdata._uploads["since"] = int(_clock[0]) - 4 * _H
        return _warned()
    _warned()
    ok(_waited(), "a poll of a backup with files waiting warns: %r" % bbdata._uploads)
    ok(bbdata._uploads["since"] == int(_clock[0]) - 4 * _H - 2, "and the wait is the one on record")
    with open(bbdata.PAUSEINFO, "w") as fh:
        fh.write('<x pauseuntil_gmt_millis="%d" pauseuntil_reason="action_pause_backup" />' % ((_clock[0] + 900) * 1000))
    ok(not _warned() and bbdata._uploads["since"] == int(_clock[0]), "the client's pause file ends it, and starts the wait again")
    os.unlink(bbdata.PAUSEINFO)
    ok(_waited(), "it is back three hours after the pause")
    for _n, _t in (("topdirs.xml.future", 'numtopdirs="28" next_to_index="14"'), ("filestats.xml.future", 'everythingnum="1"')):
        with open(os.path.join(bbdata.FLISTS, _n), "w") as fh:
            fh.write(_t)
        os.utime(os.path.join(bbdata.FLISTS, _n), (_clock[0] + 2, _clock[0] + 2))
    # _gather() says no lister is running, so this says one is.
    bbdata.scan_progress = lambda live: _no_kept["scan_progress"](True)
    ok(not _warned() and bbdata._uploads["since"] == int(_clock[0]), "and file lists being made do the same")
finally:
    for _n, _v in _no_kept.items():
        setattr(bbdata, _n, _v)
    _fresh()
    _clock[0], _log, bbconfig._cache = _kept_time, _kept_text, _no_cache

# ---- what an import would change, before it changes it --------------------------------
# The preview reads the same records the import would write, so the two are held
# to each other here: what it says, that it writes nothing, that a section left
# out of the choice stays as it was, and that it finds nothing left to say once
# the file is in. It is shown on a page, so nothing secret may be in it.
_pv_kept = [(m, n, getattr(m, n)) for m, names in (
    (bbapi, ("DIR", "KEYS", "LOCK", "SETTINGS")), (bbnotify, ("CONF", "STATE")), (bbquiet, ("CONF",)),
    (bbdismiss, ("STORE", "_cache")), (bbwine, ("STORE", "MANIFEST", "APPLIED", "CLIENT_VERSION")),
    (bbrecover, ("STORE", "STATE")), (bbmounts, ("STORE", "APPLIED", "DOSDEVICES")), (bbdoctor, ("STORE",)),
    (bbexclude, ("FILE",)), (bbconfig, ("available", "cached", "read", "_run", "_cache"))) for n in names]
_pv_dir = os.path.join(FIX, "xfer-preview")
os.makedirs(_pv_dir)
_pv_secrets = ["t0ken-old", "t0ken-new", "us3r", "p4ssw0rd", "h00k-path", "qu3ry-key", "templ4te-key", "s1gn-in",
               "my passphrase"]


def _pv_files():
    """Every file in the store as (name, bytes, mtime), and the folders' own
    times, which a temporary file made and removed would move."""
    out = []
    for at, _, names in os.walk(_pv_dir):
        out.append((at, None, os.stat(at).st_mtime_ns))
        for n in sorted(names):
            p = os.path.join(at, n)
            with open(p, "rb") as fh:
                out.append((p, fh.read(), os.stat(p).st_mtime_ns))
    return out


def _pv_row(got, name):
    return next(r for r in got["sections"] if r["section"] == name)


def _pv_no_wine(args):
    raise AssertionError("a preview started Wine")


try:
    _point(_pv_dir); _point_recover(_pv_dir)
    shutil.copy(_src + "/bb64-patches", bbwine.MANIFEST)
    with open(bbexclude.FILE, "w") as fh:
        fh.write(_CLIENT_XML)
    bbapi.set_enabled(True)
    _k_keep, _s1 = bbapi.create("wall display", ["read"])
    _k_back, _s2 = bbapi.create("old laptop", ["read"])
    bbnotify.save({"endpoints": [
        {"id": "e1", "kind": "ntfy", "label": "phone", "url": "https://us3r:p4ssw0rd@example.invalid/h00k-path?k=qu3ry-key",
         "auth": "basic", "user": "s1gn-in", "token": "t0ken-new"},
        {"id": "e2", "kind": "custom", "label": "pager", "url": "https://example.invalid/2",
         "template": '{"key": "templ4te-key", "m": "{message}"}'},
        {"id": "e3", "kind": "slack", "label": "team", "url": "https://example.invalid/3"}],
        "events": {"milestone": False}, "skipped_threshold": 7})
    bbquiet.save({"enabled": True, "windows": [{"days": [0, 4], "start": "22:00", "end": "07:00"}]})
    bbdismiss.dismiss("licence", "The licence text"); bbdismiss.set_hidden(["stale"])
    bbrecover.save(True); bbdoctor.save({"read_depth": 7, "read_until_found": False}); bbmounts.save("m")
    bbwine.save({"WINE_CASE_CACHE": False})
    bbexclude.add({"skipFirstCharThenStartsWith": ":\\Media\\", "hasFileExtension": "iso"})
    bbconfig.available = lambda: True
    bbconfig._run = _pv_no_wine
    bbconfig.cached = lambda: {"settings": {"num_backup_threads": "6", "net_auto_throttle": True}}
    _pv_file = json.loads(json.dumps(bbsettings.export("my passphrase")))
    _pv_plain = json.loads(json.dumps(bbsettings.export()))
    _pv_secrets += [_s1, _s2] + [r["hash"] for r in bbapi._read()]

    _got = bbsettings.preview(_pv_file, "my passphrase")
    ok([r["section"] for r in _got["sections"]] == list(bbsettings.SECTIONS) and
       all(r["state"] == "same" and not r["changes"] and r["can_apply"] for r in _got["sections"]),
       "a file that matches says so of every section: %r" % [(r["section"], r["changes"]) for r in _got["sections"] if r["state"] != "same"])
    ok(len(_pv_row(_got, "api_keys")["kept"]) == 2, "and names the keys that stay")

    # Now make this container differ from the file in every section.
    bbapi.revoke(_k_back["id"])
    _k_gone, _s3 = bbapi.create("phone app", ["read", "report"])
    _pv_secrets += [_s3] + [r["hash"] for r in bbapi._read()]
    bbapi.set_enabled(False)
    bbnotify.save({"endpoints": [
        {"id": "e1", "kind": "ntfy", "label": "phone", "url": "https://example.invalid/other", "auth": "bearer", "token": "t0ken-old"},
        {"id": "e2", "kind": "custom", "label": "pager", "url": "https://example.invalid/2", "template": '{"m": "{message}"}'},
        {"id": "e9", "kind": "gotify", "label": "attic", "url": "https://example.invalid/9", "token": "t0ken-old"}]})
    bbquiet.save({"enabled": False, "windows": [{"days": [1], "start": "01:00", "end": "02:00"}]})
    bbdismiss.reset(); bbdismiss.set_hidden([]); bbdismiss.dismiss("renewal", "The renewal text")
    bbrecover.clear(); bbdoctor.save({"read_depth": 3, "read_until_found": True}); bbmounts.save("n")
    bbwine.save({"WINE_CASE_CACHE": True, "WINE_OFD_LOCKS": False})
    bbexclude.save([bbexclude.normalise({"endsWith": "\\thumbs.db"})])
    _pv_client = {"num_backup_threads": "9", "net_auto_throttle": True}
    bbconfig.cached = lambda: {"settings": dict(_pv_client)}

    _before = _pv_files()
    _log, sys.stderr = sys.stderr, io.StringIO()
    try:
        _got = bbsettings.preview(_pv_file, "my passphrase")
    finally:
        _pv_err, sys.stderr = sys.stderr.getvalue(), _log
    ok(_pv_files() == _before and len(_before) > 9, "a preview leaves every file in the store as it was, bytes and times (%d looked at)" % len(_before))
    _said = json.dumps(_got) + _pv_err
    ok(not [s for s in _pv_secrets if s in _said], "and has no token, hash, address, template or passphrase in it: %r"
       % [s for s in _pv_secrets if s in _said])
    _lines = {r["section"]: r["changes"] for r in _got["sections"]}
    ok(all(r["state"] == "changes" for r in _got["sections"]), "every section that differs says so")
    _is_key = lambda r: '"%s" (%s)' % (r["label"], r["id"])
    ok(_lines["api_keys"] == ["The API is switched on",
                              "Stops working: %s, which is not in the file" % _is_key(_k_gone),
                              "Works again, though it is revoked or expired here: %s, permissions read" % _is_key(_k_back)]
       and _pv_row(_got, "api_keys")["kept"] == [_is_key(_k_keep)],
       "the keys that stop, come back and stay are named: %r" % _lines["api_keys"])
    ok(_lines["notifications"] == [
        'Endpoint "phone" (ntfy): address changes, token changes, sign-in changes from bearer to basic, user name changes',
        'Endpoint "pager" (custom): message template changes', 'Endpoint added: "team" (slack)',
        'Endpoint removed: "attic" (gotify)', "Notify for Milestone: on to off", "Files skipped, send from: 1 to 7"],
       "the endpoints are described without their values: %r" % _lines["notifications"])
    ok(_lines["quiet_hours"] == ["Quiet hours: off to on", "Window removed: Tue, 01:00 to 02:00",
                                 "Window added: Mon Fri, 22:00 to 07:00"], "quiet hours: %r" % _lines["quiet_hours"])
    ok(_lines["warnings"] == ["Dismissed: The licence text", "No longer dismissed: The renewal text",
                              "Switched off: No completed backup"], "warnings: %r" % _lines["warnings"])
    ok(_lines["recovery"] == ["Automatic recovery: following ENABLE_WATCHDOG (off) to on"], "recovery: %r" % _lines["recovery"])
    ok(_lines["doctor"] == ["Levels searched below each drive: 3 to 7", "Search until a file is found: on to off"],
       "bb-doctor: %r" % _lines["doctor"])
    ok(_lines["mountpoints"] == ["Drives: N: to M:"], "datasets: %r" % _lines["mountpoints"])
    ok(len(_lines["wine"]) == 2 and any(l.endswith(": on to off") for l in _lines["wine"])
       and any("off to following the variable (" in l for l in _lines["wine"]),
       "a Wine switch the file does not name goes back to its variable: %r" % _lines["wine"])
    ok(_lines["exclusions"] == ["Rule removed: ends with \\thumbs.db", "Rule added: folder :\\Media\\, extension iso"],
       "exclusions: %r" % _lines["exclusions"])
    ok(_lines["client"] == ["Backup threads: 9 to 6"], "the client's settings that differ, old and new: %r" % _lines["client"])
    _names = dict(bbsettings.KIND_LABELS, **{k: l for k, l, _, _ in bbnotify.EVENTS})
    ok(all(_names.get(k) == l for k, l, _, _, _ in bbweb.WARNING_KINDS), "every kind of warning is named as the page names it")
    bbconfig.cached = lambda: None
    _row = _pv_row(bbsettings.preview(_pv_file, "my passphrase"), "client")
    ok("no reading" in _row["notes"][0] and _row["changes"] == ["Backup threads: not known to 6", "Automatic throttle: not known to on"],
       "with no reading in hand it says so and lists the file's values: %r" % _row)
    bbconfig.cached = lambda: {"settings": dict(_pv_client)}

    # A file made without a passphrase, and one from a container that differs.
    _got = bbsettings.preview(_pv_plain)
    ok(_pv_row(_got, "api_keys")["state"] == "absent" and not _pv_row(_got, "api_keys")["can_apply"]
       and "without a passphrase" in _pv_row(_got, "api_keys")["skipped"][0], "a file with no keys in it says so")
    ok(not [l for l in _pv_row(_got, "notifications")["changes"] if "ndpoint" in l] and
       "existing ones are kept" in _pv_row(_got, "notifications")["notes"][0], "and that the endpoints here stay")
    _man, bbwine.MANIFEST = bbwine.MANIFEST, _pv_dir + "/none"
    _xml, bbexclude.FILE = bbexclude.FILE, _pv_dir + "/none"
    _got = bbsettings.preview(_pv_file, "my passphrase")
    bbwine.MANIFEST, bbexclude.FILE = _man, _xml
    ok([_pv_row(_got, n)["state"] for n in ("wine", "exclusions")] == ["skipped"] * 2,
       "a section that cannot be applied here is not offered as a change")

    # What the import refuses the preview refuses, in the same words, with
    # nothing from the encrypted part in them.
    def _says(fn, doc, phrase):
        try:
            fn(doc, phrase)
        except ValueError as exc:
            return str(exc)
        return "accepted"

    def _pv_altered(change):
        doc = json.loads(json.dumps(_pv_file))
        inner = bbsettings.open_("my passphrase", doc["secrets"])
        change(doc["sections"], inner)
        doc["secrets"] = bbsettings.seal("my passphrase", inner)
        return doc
    for _what, _doc, _phrase in (
            ("a wrong passphrase", _pv_file, "my passphrasf"), ("no passphrase", _pv_file, None),
            ("a bad window", _pv_altered(lambda s, x: s["quiet_hours"].update(windows=[{"days": [9]}])), "my passphrase"),
            ("a key with a bad time", _pv_altered(lambda s, x: x["api_keys"]["records"][0].update(created="qu3ry-key")), "my passphrase"),
            ("an endpoint with no scheme", _pv_altered(lambda s, x: x["endpoints"][0].update(url="us3r:p4ssw0rd@h00k-path")), "my passphrase"),
            ("warnings as a list", _pv_altered(lambda s, x: s["warnings"].update(dismissed=["x"])), "my passphrase")):
        _one, _two = _says(bbsettings.preview, _doc, _phrase), _says(bbsettings.import_, _doc, _phrase)
        ok(_one == _two != "accepted" and not [s for s in _pv_secrets if s in _one],
           "%s is refused alike by both: %r" % (_what, _one))
    ok(_pv_files() == _before, "with nothing written by any of them")
    _far = _pv_altered(lambda s, x: x["api_keys"]["records"][0].update(expires=10 ** 30))
    ok("too far off" in " ".join(_pv_row(bbsettings.preview(_far, "my passphrase"), "api_keys")["changes"]),
       "an expiry past the end of the calendar is still described")
    ok(_says(lambda d, p: bbsettings.preview(d, p, ["nope"]), _pv_file, "my passphrase").startswith("unknown sections"),
       "a section that does not exist is refused")

    # The two routes, over HTTP. Choosing nothing must never mean everything.
    _httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), bbweb.Handler)
    threading.Thread(target=_httpd.serve_forever, daemon=True).start()
    _send = lambda path, **body: _post(path, json.dumps(body))
    _log, sys.stderr = sys.stderr, io.StringIO()
    try:
        _st, _got = _send("/manage/settings/preview", doc=_pv_file, passphrase="my passphrase", sections=["doctor"])
        ok(_st == 200 and [r["section"] for r in _got["sections"]] == ["doctor"], "the route answers for the sections asked about")
        ok(_send("/manage/settings/preview", doc=_pv_file, passphrase="my passphrase")[1].get("sections", [None])[0]["section"] == "api_keys",
           "and for all of them when none are named")
        ok(_send("/manage/settings/preview", doc=_pv_file, passphrase="wrong one")[0] == 400, "a wrong passphrase is a 400")
        ok(_send("/manage/settings/preview", doc=[1])[0] == 400, "and so is a file that is not one")
        _c = http.client.HTTPConnection("127.0.0.1", _httpd.server_port, timeout=10)
        _c.request("POST", "/manage/settings/preview", "{}")
        ok(_c.getresponse().status == 403, "the preview is guarded like every other POST")
        _c.close()
        _st, _got = _send("/manage/settings/import", doc=_pv_file, passphrase="my passphrase", sections=[])
        ok(_st == 400 and "no sections" in _got.get("error", "") and _pv_files() == _before, "an import of no sections changes nothing: %r" % _got)
        ok(bbsettings.import_(_pv_file, "my passphrase", [])["applied"] == [] and _pv_files() == _before,
           "nor does an empty list given to the import itself")
        _was_quiet = bbquiet.load()
        _st, _got = _send("/manage/settings/import", doc=_pv_file, passphrase="my passphrase", sections=["doctor"])
        ok(_st == 200 and _got["applied"] == ["doctor"] and bbquiet.load() == _was_quiet and bbdoctor.load()["read_depth"] == 7,
           "an import of one section leaves the rest")
        _pv_err = sys.stderr.getvalue()
    finally:
        sys.stderr = _log
        _httpd.shutdown(); _httpd.server_close()
    ok(not [s for s in _pv_secrets if s in _pv_err], "the container log holds none of it either")

    # In the terminal.
    _spec = importlib.util.spec_from_loader("bbsettingscli", SourceFileLoader("bbsettingscli", os.path.join(BETA, "bin", "bb-settings")))
    _tool = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_tool)

    def _tool_says(*argv):
        out, before = io.StringIO(), sys.argv
        sys.argv = ["bb-settings"] + list(argv)
        try:
            with contextlib.redirect_stdout(out):
                _tool.main()
        except SystemExit as exc:
            out.write(str(exc))
        finally:
            sys.argv = before
        return out.getvalue()
    with open(os.path.join(FIX, "pv.json"), "w") as fh:
        json.dump(_pv_file, fh)
    with open(os.path.join(FIX, "pv.pass"), "w") as fh:
        fh.write("my passphrase\n")
    _args = (os.path.join(FIX, "pv.json"), "--passphrase-file", os.path.join(FIX, "pv.pass"))
    _before = _pv_files()
    _said = _tool_says("preview", *_args)
    ok("Window added: Mon Fri, 22:00 to 07:00" in _said and "bb-doctor (doctor): already the same here" in _said
       and "Nothing was written." in _said and _pv_files() == _before and not [s for s in _pv_secrets if s in _said],
       "bb-settings preview says the same and writes nothing")
    ok("at least one section" in _tool_says("import", *_args, "--only", "") and _pv_files() == _before,
       "bb-settings --only with no sections imports nothing")

    # Once the file is in, a preview of it finds nothing to say.
    bbconfig.read = lambda force=False: bbconfig.cached()
    bbsettings.import_(_pv_file, "my passphrase",
                       write_client=lambda k, v: (_pv_client.update({k: str(v)}), (True, ""))[1])
    _got = bbsettings.preview(_pv_file, "my passphrase")
    ok(all(r["state"] == "same" for r in _got["sections"]), "after the import the same file has nothing left to change: %r"
       % [(r["section"], r["changes"]) for r in _got["sections"] if r["state"] != "same"])

    # A damaged file here is one an import puts right, so the page must offer to.
    # The second kind of damaged key list fails after the first key was read.
    with open(bbapi.KEYS) as fh:
        _halfway = json.load(fh)
    _halfway[1]["scopes"] = 5
    for _name, _path, _bad in (
            ("api_keys", bbapi.KEYS, [None]), ("api_keys", bbapi.KEYS, _halfway),
            ("quiet_hours", bbquiet.CONF, {"windows": 5}),
            ("warnings", bbdismiss.STORE, {"keys": {"licence": {"at": "qu3ry-key", "text": "x"}}, "hidden": []})):
        with open(_path, "w") as fh:
            json.dump(_bad, fh)
        try:
            _row = _pv_row(bbsettings.preview(_pv_file, "my passphrase"), _name)
        except Exception as exc:
            _row = {"changes": repr(exc)}
        ok(_row == {"section": _name, "label": bbsettings.LABELS[_name], "state": "changes", "can_apply": True,
                    "changes": ["What is stored here cannot be read, and would be replaced"],
                    "kept": [], "skipped": [], "notes": []},
           "a damaged %s here is offered for replacement: %r" % (os.path.basename(_path), _row))
        _did = bbsettings.import_(_pv_file, "my passphrase", [_name])["applied"]
        ok(len(_did) == 1 and _pv_row(bbsettings.preview(_pv_file, "my passphrase"), _name)["state"] == "same",
           "and the import does replace it: %r" % _did)
    for _bad in ({"endpoints": 5}, {"events": 5}, {"endpoints": [{"id": [1]}]}, {"skipped_threshold": float("inf")}):
        with open(bbnotify.CONF, "w") as fh:
            json.dump(_bad, fh)
        try:
            _did = (_pv_row(bbsettings.preview(_pv_file, "my passphrase"), "notifications")["can_apply"],
                    len(bbsettings.import_(_pv_file, "my passphrase", ["notifications"])["applied"]),
                    _pv_row(bbsettings.preview(_pv_file, "my passphrase"), "notifications")["state"])
        except Exception as exc:
            _did = repr(exc)
        ok(_did == (True, 1, "same"), "so is a notifications file with %r in it: %r" % (_bad, _did))
finally:
    for _mod, _n, _v in _pv_kept:
        setattr(_mod, _n, _v)

# nginx gives up on a slow answer, and a preview looks up every endpoint's name.
ok(_waits("/monitor/manage/settings/preview") > 300 and _waits("/monitor/manage/settings/export") == 30,
   "nginx waits for a preview while DNS is failing")

# The page's side of it. The import must send the file that was checked, for the
# boxes left ticked, and there must be no way to send one that was not checked.
_XFER_JS = r"""
var src = require('fs').readFileSync(0, 'utf8'), els = {}, sent = [], reads = [], out = {}, loads = [];
function el(id){
  return els[id] || (els[id] = {innerHTML: '', textContent: '', value: '', hidden: false, disabled: false, files: [], on: {},
    addEventListener: function(ev, f){ this.on[ev] = f; }, scrollIntoView: function(){}});
}
var boxes = [];
global.document = {getElementById: el, querySelectorAll: function(){
  var html = el('xfer-preview').innerHTML;
  if(boxes.html !== html){
    boxes = (html.match(/<input[^>]*>/g) || []).map(function(t){
      return {value: /value="([^"]*)"/.exec(t)[1], checked: / checked/.test(t), disabled: / disabled/.test(t)}; });
    boxes.html = html;
  }
  return boxes; }};
global.FileReader = function(){ this.readAsText = function(f){ this.result = f.text; reads.push(this); }; };
global.post = function(path, body){ return new Promise(function(done, bad){ sent.push({path: path, body: body, done: done, bad: bad}); }); };
global.WD_DIRTY = true; global.EXC_EDIT = 1;
global.excFill = function(){ loads.push('form cleared'); }; global.excMode = function(i){ EXC_EDIT = i; };
['Notify','Quiet','Notices','Doctor','Watchdog','Mounts','Wine','Exclusions','Client'].forEach(function(n){
  global['load' + n] = function(){ loads.push(n); }; });
(0, eval)(src);
function settle(){ return new Promise(function(done){ setTimeout(done, 5); }); }
function row(name, state, can){ return {section: name, label: '<b>' + name, state: state, can_apply: can, changes: state === 'changes' ? ['<i>x'] : [], kept: [], skipped: [], notes: []}; }
var answer = {ok: true, body: {sections: [row('doctor', 'changes', true), row('quiet_hours', 'changes', true),
                                          row('client', 'same', true), row('wine', 'skipped', false)]}};
function choose(text){ el('xfer-file').files = [{text: text}]; el('xfer-file').on.change(); }
function off(){ return el('xfer-import').disabled; }
var imports = function(){ return sent.filter(function(s){ return /import/.test(s.path); }); };
out.start = [el('xfer-check').disabled, off()];
choose('{"a": 1}');
out.chosen = [el('xfer-check').disabled, off()];
el('xfer-import').on.click(); out.unchecked = sent.length;
el('xfer-pass').value = 'p1';
el('xfer-check').on.click(); reads.pop().onload();
// Changed while the answer is on its way: the answer is for the old one.
el('xfer-pass').value = 'p2'; el('xfer-pass').on.input();
sent[0].done(answer);
settle().then(function(){
  out.late = [off(), el('xfer-preview').innerHTML];
  el('xfer-check').on.click(); reads.pop().onload(); sent[1].done(answer);
  return settle();
}).then(function(){
  out.checked = [sent[1].path, off(), document.querySelectorAll().map(function(b){ return [b.value, b.checked, b.disabled]; })];
  out.escaped = !/<b>|<i>/.test(el('xfer-preview').innerHTML);
  document.querySelectorAll().forEach(function(b){ b.was = b.checked; b.checked = false; });
  el('xfer-preview').on.change(); out.none = off();
  el('xfer-import').on.click(); out.noneSent = imports().length;
  document.querySelectorAll()[0].checked = true; el('xfer-preview').on.change();
  el('xfer-file').files = [{text: '{"a": 2}'}];      // changed under it, with no event
  el('xfer-import').on.click(); el('xfer-import').on.click();
  out.sent = imports().map(function(s){ return s.body; });
  // Nothing can be checked while it runs, whatever is typed meanwhile.
  var before = sent.length;
  el('xfer-pass').on.input(); out.busy = [el('xfer-check').disabled];
  el('xfer-check').on.click(); out.busy.push(sent.length - before, reads.length, el('xfer-imsg').textContent);
  imports()[0].done({ok: true, body: {applied: ['doctor', 'recovery', 'exclusions', 'api_keys: 2 keys'], skipped: [], notes: []}});
  return settle();
}).then(function(){
  out.after = [off(), el('xfer-preview').innerHTML, loads, WD_DIRTY, EXC_EDIT, el('xfer-check').disabled];
  choose('nonsense'); el('xfer-check').on.click(); reads.pop().onload();
  out.bad = [el('xfer-err').textContent, off()];
  choose('{}'); el('xfer-check').on.click(); reads.pop().onload(); sent[sent.length - 1].bad();
  return settle();
}).then(function(){ out.dead = [el('xfer-err').hidden, el('xfer-cmsg').textContent, el('xfer-check').disabled, off()];
  console.log(JSON.stringify(out)); });
"""
if shutil.which("node"):
    _js = bbweb.SETTINGS_HTML
    _run = subprocess.run(["node", "-e", _XFER_JS], capture_output=True, text=True, timeout=60,
                          input=re.search(r"^function esc\(.*?\}\); \}\n", _js, re.S | re.M).group(0)
                          + _js[_js.index("var XFER = null"):_js.index("loadClient();\nloadNotify();")])
    _got = json.loads(_run.stdout) if _run.returncode == 0 and _run.stdout else {}
    if not _got:
        print(_run.stderr[-2000:])
    ok(_got.get("start") == [True, True] and _got.get("chosen") == [False, True] and _got.get("unchecked") == 0,
       "a chosen file can be checked and not imported: %r" % [_got.get(k) for k in ("start", "chosen", "unchecked")])
    ok(_got.get("late") == [True, ""], "an answer for a file or passphrase since changed is dropped: %r" % _got.get("late"))
    ok(_got.get("checked") == ["manage/settings/preview", False, [["doctor", True, False], ["quiet_hours", True, False],
                                                                  ["client", False, False], ["wine", False, True]]],
       "the sections with something to do are ticked: %r" % _got.get("checked"))
    ok(_got.get("escaped") is True, "what the file names is escaped")
    ok(_got.get("none") is True and _got.get("noneSent") == 0, "with every box clear there is nothing to press")
    ok(_got.get("sent") == [{"doc": {"a": 1}, "passphrase": "p2", "sections": ["doctor"]}],
       "the import sends the file that was checked, once, for the ticked sections: %r" % _got.get("sent"))
    ok(_got.get("after") == [True, "", ["Doctor", "Watchdog", "form cleared", "Exclusions"], False, None, False],
       "then the check is spent and only the cards written are read again: %r" % _got.get("after"))
    ok(_got.get("busy") == [True, 0, 0, "Importing."], "nothing can be checked while an import runs: %r" % _got.get("busy"))
    ok("not JSON" in (_got.get("bad") or [""])[0] and _got["bad"][1], "a file that is not JSON says so")
    ok(_got.get("dead") == [False, "", False, True], "and a container that does not answer leaves the check to be tried again: %r" % _got.get("dead"))
else:
    print("SKIP the import preview on the page: no node here")

# ---- the ready-made blocks for a new key ---------------------------------------------
# The API tab fills them in by itself, so nothing on the server would notice a field
# that was renamed or a line of YAML out of place. The page's own function runs here.
def _yaml(text):
    """The YAML the two blocks are written in, and no more: maps and lists by
    indentation, quoted and plain values, whole-line comments. Raises ValueError
    for anything else."""
    rows = []
    for line in text.splitlines():
        if not line.strip() or line.strip().startswith("#"):
            continue
        if "\t" in line:
            raise ValueError("a tab: %r" % line)
        at = len(line) - len(line.lstrip())
        line = line.strip()
        if line.startswith("- "):       # "- a: b" opens a map two columns further in
            rows.append((at, "-"))
            at, line = at + 2, line[2:]
        rows.append((at, line))

    def value(v):
        if v[:1] in '"[':
            return json.loads(v)
        if not re.fullmatch(r"[\w./-]+", v):
            raise ValueError("a plain value that needs quotes: %r" % v)
        return {"true": True, "false": False}.get(v, int(v) if v.isdigit() else v)

    def block(i, at):
        out = [] if rows[i][1] == "-" else {}
        while i < len(rows) and rows[i][0] == at:
            if (rows[i][1] == "-") != isinstance(out, list):
                raise ValueError("a list and a map together at %r" % (rows[i],))
            if rows[i][1] == "-":
                item, i = block(i + 1, rows[i + 1][0])
                out.append(item)
                continue
            m = re.fullmatch(r"(\w+):(?: (.+))?", rows[i][1])
            if not m or m.group(1) in out:
                raise ValueError("not a new key: %r" % rows[i][1])
            if m.group(2):
                out[m.group(1)], i = value(m.group(2)), i + 1
            elif i + 1 < len(rows) and rows[i + 1][0] > at:
                out[m.group(1)], i = block(i + 1, rows[i + 1][0])
            else:
                raise ValueError("%s holds nothing" % m.group(1))
        if i < len(rows) and rows[i][0] > at:
            raise ValueError("indented too far: %r" % rows[i][1])
        return out, i
    out, end = block(0, 0)
    if end != len(rows):
        raise ValueError("left over: %r" % rows[end][1])
    return out


ok(_yaml('a:\n  - b: "x: y"\n    c: 5\n  - b: no\nd: ["e"]') == {"a": [{"b": "x: y", "c": 5}, {"b": "no"}], "d": ["e"]},
   "the YAML reader used below reads what it should")
ok(all(raises(_yaml, t) for t in ("a:\n  b: 1\n   c: 2", "a: b: c", "a: {{ x }}", "a:\nb: 1", "a: 1\na: 2")), "and refuses what it should")

if shutil.which("node"):
    _js = bbweb.KEYS_HTML
    _make = re.search(r"^function snippets\(.*?^}\n", _js, re.S | re.M).group(0)

    def _snips(proto, host, path, key):
        run = subprocess.run(["node", "-e", _make + "console.log(JSON.stringify(snippets(%s, %s)))" % (
            json.dumps({"protocol": proto, "host": host, "pathname": path}), json.dumps(key))],
            capture_output=True, text=True, timeout=60)
        if run.returncode:
            print(run.stderr[-2000:])
        return {i: t for i, _, t in json.loads(run.stdout or "[]")}

    _slot = "bb64_1a2b3c4d_" + "x" * 43
    _tls = _snips("https:", "tower.example:5800", "/monitor/apikeys", _slot)
    _http = _snips("http:", "[fe80::1]:5800", "/nas/monitor/apikeys", _slot)
    ok(list(_tls) == ["curl", "ha", "prometheus"], "there are three blocks")
    # curl: the last line is the command, and a shell reads it as written.
    import shlex
    _cmd = shlex.split(_tls["curl"].splitlines()[-1])
    ok(_cmd == ["curl", "-k", "-H", "Authorization: Bearer " + _slot, "https://tower.example:5800/api/v1/status"],
       "the curl line: %r" % _cmd)
    ok("'" not in _tls["curl"] and _http["curl"].count("\n") == 1 and "-k" not in _http["curl"]
       and "http://[fe80::1]:5800/nas/api/v1/status" in _http["curl"],
       "over http it has no -k, and a proxy's own path is kept: %r" % _http["curl"])

    for _which, _blocks, _base in (("https", _tls, "https://tower.example:5800/api/v1/"),
                                   ("http", _http, "http://[fe80::1]:5800/nas/api/v1/")):
        _rest = _yaml(_blocks["ha"])["rest"][0]
        _url, _asked = _rest["resource"].split("?fields=")
        ok(_url == _base + "status" and _rest["headers"] == {"Authorization": "Bearer " + _slot}
           and _rest.get("verify_ssl") == (False if _which == "https" else None),
           "Home Assistant over %s asks the right address: %r" % (_which, _rest["resource"]))
        _job = _yaml(_blocks["prometheus"])["scrape_configs"][0]
        _host = _base.split("//")[1].split("/")[0]
        ok(_job["scheme"] == _which and _job["static_configs"] == [{"targets": [_host]}]
           and _job["scheme"] + "://" + _host + _job["metrics_path"] == _base + "metrics"
           and _job["authorization"] == {"type": "Bearer", "credentials": _slot}
           and _job.get("tls_config") == ({"insecure_skip_verify": True} if _which == "https" else None),
           "and Prometheus: %r" % _job)
    for _p in ("/api/v1/status", "/api/v1/metrics"):
        ok(bbweb.Handler._api_route(types.SimpleNamespace(_api_status=1, _api_metrics=1), "GET", _p) == ("read", 1),
           "%s is there and needs read, as the page takes it to" % _p)

    # Every field a sensor reads is one the status really sends.
    _sensors, _used, _bad = _rest["sensor"], set(), []
    for _s in _sensors:
        _templates = _s["value_template"] + _s.get("availability", "")
        _paths = [m.split(".") for m in re.findall(r"value_json\.([\w.]+)", _templates)]
        _paths += [["backup", m] for m in re.findall(r"\bb\.(\w+)", _templates)]
        for _path in _paths:
            _used.add(_path[0])
            _at = _full
            for _k in _path:
                _at = _at.get(_k) if isinstance(_at, dict) else None
            if _at is None:
                _bad.append(".".join(_path))
        if "unit_of_measurement" in _s and " is number " not in _s.get("availability", ""):
            _bad.append("%s has a unit and no check for a missing number" % _s["name"])
    ok(len(_sensors) == 5 and not _bad, "every field the sensors read is in the payload, and may be missing: %r" % _bad)
    ok(set(_asked.split(",")) == _used, "and the request asks for those and no others: %r" % sorted(_used))
    ok(len({_s["unique_id"] for _s in _sensors}) == 5, "each sensor has its own id")

    # The guide shows the same three.
    with open(os.path.join(HERE, "..", "docs", "api-v1.md"), encoding="utf-8") as fh:
        _guide = fh.read()
    for _i, _t in _snips("https:", "<host>:<port>", "/monitor/apikeys", _slot).items():
        ok("\n" + _t + "```\n" in _guide, "api-v1.md has the %s block as the page writes it" % _i)

    # Showing and copying them. Without read there is nothing they could do, and
    # one key's blocks must not stay beside the next key.
    _SNIP_JS = r"""
var src = require('fs').readFileSync(0, 'utf8'), els = {}, out = {};
function el(id){ return els[id] || (els[id] = {innerHTML: '', value: '', textContent: '', calls: [], addEventListener: function(){},
  focus: function(){ this.calls.push('focus'); }, select: function(){ this.calls.push('select'); }}); }
global.document = {getElementById: el}; global.location = {protocol: 'http:', host: 'h:1', pathname: '/monitor/apikeys'};
global.prompt = function(){ out.prompted = true; };
var clip; Object.defineProperty(global, 'navigator', {get: function(){ return {clipboard: clip}; }});
(0, eval)(src);
showSnippets({scopes: ['read', 'report']}, 'bb64_KEY');
out.shown = [el('snippets').innerHTML.indexOf('unencrypted') > 0, el('snip-ha').value.indexOf('bb64_KEY') > 0,
             el('snippets').innerHTML.indexOf('bb64_KEY')];
var labels = (el('snippets').innerHTML.match(/<label for="snip-/g) || []).length;
var boxes = (el('snippets').innerHTML.match(/<textarea [^>]*readonly[^>]*autocomplete="off"/g) || []).length;
out.labelled = [labels, boxes];
showSnippets({scopes: ['read:files']}, 'bb64_NEXT'); out.without = el('snippets').innerHTML;
location.protocol = 'https:'; showSnippets({scopes: ['read']}, 'bb64_K'); out.tls = el('snippets').innerHTML.indexOf('unencrypted');
function press(){ var said = {textContent: ''}; copySnippet({getAttribute: function(){ return 'snip-ha'; }, nextElementSibling: said});
  return new Promise(function(done){ setTimeout(function(){ done(said.textContent); }, 5); }); }
press().then(function(t){ out.none = [t, el('snip-ha').calls.splice(0)];
  clip = {writeText: function(t){ out.copied = t === el('snip-ha').value; return Promise.resolve(); }}; return press();
}).then(function(t){ out.clip = [t, el('snip-ha').calls.splice(0)];
  clip = {writeText: function(){ return Promise.reject(new Error('no')); }}; return press();
}).then(function(t){ out.refused = [t, el('snip-ha').calls.splice(0)]; console.log(JSON.stringify(out)); });
"""
    _esc = re.search(r"^function esc\(.*?\}\); \}\n", _js, re.S | re.M).group(0)
    _run = subprocess.run(["node", "-e", _SNIP_JS], capture_output=True, text=True, timeout=60,
                          input=_esc + _js[_js.index("function snippets("):_js.index("document.getElementById('create')")])
    _got = json.loads(_run.stdout) if _run.returncode == 0 and _run.stdout else {}
    if not _got:
        print(_run.stderr[-2000:])
    ok(_got.get("shown") == [True, True, -1] and _got.get("tls") == -1,
       "a key with read gets the blocks, and http is said to be unencrypted: %r" % _got.get("shown"))
    ok(_got.get("labelled") == [3, 3], "each in a labelled box that cannot be typed in: %r" % _got.get("labelled"))
    ok(_got.get("without") == "", "a key without read gets none, and the last key's are gone")
    _hand = ["Selected. Press Ctrl+C or Cmd+C to copy it.", ["focus", "select"]]
    ok(_got.get("none") == _hand and _got.get("refused") == _hand and "prompted" not in _got,
       "with no clipboard, or one that refuses, the text is selected and nothing says Copied: %r" % _got.get("none"))
    ok(_got.get("clip") == ["Copied.", []] and _got.get("copied") is True, "with one it is copied whole: %r" % _got.get("clip"))
    ok(re.search(r"showSnippets\(res\.body\.key, res\.body\.secret\)", _js) and _make.count("fetch(") == _make.count("post(") == 0,
       "they are made in the browser from the answer that brought the key")
else:
    print("SKIP the ready-made blocks: no node here")

if XPASS:
    print("%d expected failures now pass and should become plain assertions:" % len(XPASS))
    for m in XPASS:
        print("  " + m)
print("%d failures" % (len(FAIL) + len(XPASS)))
sys.exit(1 if (FAIL or XPASS) else 0)
