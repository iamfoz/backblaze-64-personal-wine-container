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
import calendar, contextlib, importlib.util, io, itertools, json, os, re, shutil, subprocess, sys, tempfile, threading, time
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
bbdata.MPLOG = os.path.join(FIX, "multipart.log")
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
bbdata._inflight = {}
del bbdata._recent[:]
bbdata._completed_hist.clear()
for _n, _v in _saved.items():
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
    got = bbdata.milestones({"total": TIB * 4, "done": done, "pct": 10.0}) or []
    return "tb1" in [m["key"] for m in got]


ok(_tb1(TIB) is True, "the first-terabyte milestone fires at a tebibyte")
ok(_tb1(TIB - 1) is False, "and not one byte earlier")
ok(_tb1(10 ** 12) is False,
   "a decimal terabyte does not fire it, which is the gauge reading 931.3 GB")
ok(bbdata.human(TIB) == "1.0 TB", "human() agrees on where a terabyte starts")
ok(bbdata.milestones({"total": 0, "done": 0}) is None,
   "no totals means no judgement, as completion() also demands")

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
ok(len(_lines) == 1 and "cannot be saved" in _lines[0], "and is reported once: %s" % _lines)
os.unlink(bbquiet.STATE)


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


_before = (bbweb._quiet, bbweb._refresh_client, bbweb.bbnotify.observe, bbconfig.available, bbconfig._client_launched)
bbweb._quiet, bbweb._refresh_client, bbweb.bbnotify.observe = sch, lambda: None, lambda api: []
bbconfig.available = lambda: True
try:
    _seq = bbweb._events_seq
    ok(_poll(IN, False) is None and not sch.active, "a start inside a window sends nothing before the client is up")
    ok(bbweb._events_seq == _seq + 1, "and the rest of the poll goes on without it")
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
_real_urlopen = bbnotify.urllib.request.urlopen


class _Resp:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _urlopen_stub(answer):
    def stub(req, timeout=None):
        _opened.append(req.full_url)
        if isinstance(answer, Exception):
            raise answer
        return _Resp(answer)
    return stub


def _send(url, answer=204, kind="webhook"):
    ep = {"id": "e1", "label": "test", "kind": kind, "url": url, "auth": "none"}
    bbnotify.urllib.request.urlopen = _urlopen_stub(answer)
    log = io.StringIO()
    try:
        with contextlib.redirect_stderr(log):
            res = bbnotify.send_once(ep, "frozen", "Title", "Message", {"event": "frozen"})
    finally:
        bbnotify.urllib.request.urlopen = _real_urlopen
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

# Nothing that names a file may leave the container, whatever the payload holds.
msg = bbnotify._message("skipped", {"skipped_total": 120},
                        {"skipped_files": {"total": 120, "top_reason": "CANNOT_READ",
                                           "sample": "C:\\Jane\\payslip.pdf"}})
ok("payslip" not in msg and "120 files skipped" in msg,
   "the skipped message carries a count and a reason, never a path")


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
                              "auth": "bearer", "token": "tok-123", "user": "", "template": ""}],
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
bbconfig.available = _avail_before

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
    bbdata.ETA_HIST: json.dumps({"20200101": 9000000.5}),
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
    d = {"state": "Transmitting", "backup": bt, "threads": 4, "rate": 1.5, "sess": 7, "chunks": 2,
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
         "per_volume": bbdata.per_volume(), "remaining_shape": bbdata.remaining_shape(bt),
         "backing_up_since": bbdata.backing_up_since(), "eta_trend": bbdata._eta_trend(bt),
         "files": [("film.mkv", 10485760, 99999999, 12.34, (2, 10)), ("a.txt", 5, 0, 1, None)],
         "recent": [{"name": "film.mkv", "t": "10:00:00", "chunked": True, "done": 3, "total": 3, "bytes": 9, "first": 1, "last": 4},
                    {"name": "a.txt", "t": "10:00:00", "chunked": False, "small": True, "dedup": True},
                    {"name": "b.jpg", "t": "10:00:00", "chunked": False, "thr": 1, "bytes": 9, "secs": 2, "kbit": 36}],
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

if XPASS:
    print("%d expected failures now pass and should become plain assertions:" % len(XPASS))
    for m in XPASS:
        print("  " + m)
print("%d failures" % (len(FAIL) + len(XPASS)))
sys.exit(1 if (FAIL or XPASS) else 0)
