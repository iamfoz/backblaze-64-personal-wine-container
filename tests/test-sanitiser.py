#!/usr/bin/env python3
"""Adversarial tests for bb-report's sanitiser.

bb-report produces a bundle intended to be posted publicly on a forum or issue
tracker, built from files that contain a live authentication token, the AES key
and IV, the wrapped file encryption key, and the full path of whatever is being
uploaded. A sanitiser bug here publishes someone's private data
without any error, so this runs in CI instead of relying on anyone
remembering to check.

The fixtures use the real shapes seen in this container, not invented ones. Two
real leaks were caught this way during development: path matching stopped at
the first space, and then at the first apostrophe, leaving names like
"Jane's Old Hard Disk\\tax return 2019.pdf" sitting in the output in full.

Run:  python3 tests/test-sanitiser.py
"""
import importlib.util, os, re, sys, tempfile, zipfile
from importlib.machinery import SourceFileLoader

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(HERE, "..", "rootfs", "usr", "local", "bin", "bb-report")
spec = importlib.util.spec_from_loader("bbreport", SourceFileLoader("bbreport", TOOL))
bb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bb)

FAIL = []
def ok(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAIL.append(msg)

SALT = b"\x01" * 16
h = bb.hasher(SALT)
S = lambda t: bb.sanitise(t, h)

# --- secrets, in the exact shapes the per-thread XML carries ----------------------
AUTH = "1_20260628184950_9879b09491950b9608b19db6_f31f31634e85300804bf04edea23e99030d3341c"
AESKEY = "d0cb18f015b39363b2d14c333a13ae8e"
AESIV = "c0dca308a999ea7c9f7dc18de0856030"
FEK = "16388056dee3775d3ec0ee271de4aadb1aee20e2873fd1fa3946395e5903f6f9642bcc959b4fff19"
DONEHEX = "35092b092d2d2d09323032363036323832303338313209345f6861"
XML = f'''<bztran_thread_instruction which_thread="003"
 bz_auth_token="{AUTH}"
 hex_encoded_aesKey128="{AESKEY}"
 hex_encoded_aesIV128="{AESIV}"
 hex_encoded_encryptedFEK="{FEK}"
 hex_encoded_bz_done_line="{DONEHEX}" />'''

out = S(XML)
for name, secret in [("auth token", AUTH), ("AES key", AESKEY), ("AES IV", AESIV),
                     ("wrapped file encryption key", FEK), ("hex bz_done line", DONEHEX)]:
    ok(secret not in out, f"{name} does not survive sanitising")

# --- personal data in log lines ----------------------------------------------------
LOG = r"""2026-07-05 10:00:01 uploading D:\MediaStore\Plex [Tertiary]\Jane's Old Hard Disk\tax return 2019.pdf
2026-07-05 10:00:02 reading /drive_d/MediaStore/Photos/Holiday/IMG_0042.CR2
2026-07-05 10:00:03 account jane.doe@example.com from 192.168.1.42 mac 00:1b:44:11:3a:b7
2026-07-05 10:00:04 serial ABCDEF0123456789ABCDEF0123456789
"""
out = S(LOG)
for term in ["MediaStore", "Jane's Old Hard Disk", "tax return 2019", "Holiday", "IMG_0042",
             "Plex", "jane.doe@example.com", "192.168.1.42", "00:1b:44:11:3a:b7"]:
    ok(term not in out, f"'{term}' does not survive sanitising")
for marker in ["<email>", "<ip>", "<mac>"]:
    ok(marker in out, f"replacement marker {marker} is present")
ok("<redacted-hex>" in S("blob " + "a" * 64), "long hex blobs are redacted wholesale")

# --- what must survive, because it locates a problem without identifying anyone -----
tail = S(r"uploading D:\MediaStore\Photos\IMG_1.CR2")
ok(".CR2" in tail.upper(), "file extensions survive")
ok("D:" in tail, "drive letter survives")
ok("/drive_d/" in S(r"reading /drive_d/a/b.jpg"), "mount root survives")

# --- hashing behaviour the documentation promises -----------------------------------
a = S(r"reading /drive_d/Photos/one.jpg")
b = S(r"reading /drive_d/Photos/two.jpg")
ok(a.split("/")[2] == b.split("/")[2], "files in one directory share a directory hash")
ok(a != b, "different files hash differently")
ok(a == S(r"reading /drive_d/Photos/one.jpg"), "hashing is stable, so bundles are comparable")
ok(a != bb.sanitise(r"reading /drive_d/Photos/one.jpg", bb.hasher(b"\x02" * 16)),
   "a rotated salt breaks the link with earlier bundles")
ok(not re.search(r"Photos", a), "the directory name is absent from hashed output")

# --- arbitrary mount roots must not leak (the README documents user-named mounts) ----
leak = S(r"lrwxrwxrwx 1 app app 10 Jan 16 13:43 e: -> /Kids_Photos_2019/")
ok("Kids_Photos_2019" not in leak, "user-named mount target is hashed in ls output")
ok("volume1/homes/jane" not in S(r"df: /volume1/homes/jane 20T"), "Synology-style path is hashed")
ok("kids_photos" not in S(r"shfs 20T 8T 12T 40% /kids_photos"), "df mount point is hashed")
ok("Jane Private" not in S(r"reading /backup_volume/Jane Private/x.pdf"), "custom mount contents hashed")

# --- container-internal paths stay readable (diagnostics must stay legible) ----------
ok("/usr/local/bin/bb-monitor" in S("app 1 /usr/local/bin/bb-monitor"), "system tool path verbatim")
ok("/config/wine/dosdevices" in S("ls /config/wine/dosdevices"), "config path verbatim")
url = "https://ca000.backblaze.com/api/clientversion.xml"
ok(url in S("fetching " + url), "URLs are not mangled as paths")

# --- dotted directory names are names, not extensions --------------------------------
dotted = S(r"uploading D:\Shared\Jane.Doe\cv.docx")
ok("doe" not in dotted.lower().replace("docx", ""), "per-person folder Jane.Doe fully hashed")
ok(".docx" in dotted, "real extension on the final component kept")
ok("2019" not in S(r"reading /drive_d/Backup.2019/x.jpg"), "unknown dot-suffix on a directory hashed")
ok("2019" not in S(r"reading /drive_d/photos/Backup.2019"), "unknown dot-suffix on final component hashed")

# --- a second path on the line, after a system one --------------------------------------
def gone(line, *words):
    out = S(line)
    ok(not [w for w in words if w.lower() in out.lower()], "%s: gone from %r" % (", ".join(words), out))
def kept(line, *words):
    out = S(line)
    ok(not [w for w in (words or (line,)) if w not in out], "%s: still in %r" % (", ".join(words) or "the whole line", out))

DF = "ext4  3.6T  2.1T  1.5T  59% "
gone(DF + "/Jane_Smith_Taxes", "Jane")
gone(DF + "/Jane Smith Taxes", "Jane", "Smith", "Taxes")
kept(DF + "/Jane_Smith_Taxes", DF)
kept(DF + "/drive_d")
kept("tmpfs  64M  0  64M  0% /dev/shm")
gone("/dev/sdb1  3.6T  2.1T  1.5T  59% /Jane_Smith_Taxes", "Jane")
gone("app 9 1 /usr/bin/python3 /usr/local/bin/x --dir /Jane_Smith_Taxes", "Jane")
kept("app 9 1 /usr/bin/python3 /usr/local/bin/x --dir /Jane_Smith_Taxes", "/usr/bin/python3 /usr/local/bin/x --dir ")
gone("/usr/bin/x --dir=/Jane_Taxes,/usr/bin:/Kids_Photos", "Jane", "Kids")
gone("/dev/mapper/vg-JaneVault mounted", "Jane")
gone("nas.smith.lan:/volume1/Jane Smith Taxes", "volume1", "Jane", "smith")
gone("host:/export/Jane", "export", "Jane")
gone("/config/wine/drive_c/users/app/Jane Smith Taxes/2019.pdf", "Jane", "Smith", "2019")
gone("/config/wine/dosdevices/d:/Jane Smith/IMG_1.jpg", "Jane", "Smith", "IMG_1")
gone("/config/wine/dosdevices/c:/users/app/Documents/Jane Smith.pdf", "Jane", "Smith")
ok(S("/config/wine/dosdevices/d:/Jane/a.jpg").split(":/")[1] == S(r"D:\Jane\a.jpg").split(":\\")[1].replace("\\", "/"),
   "the same file has the same hashes through the prefix and as a Windows path")
gone("/config/wine//dosdevices/d:/Jane_Smith/a.jpg", "Jane")
gone("/config/wine//drive_c/users/app/Jane/x.pdf", "Jane")
gone("/config/wine/drive_c/users/Jane Smith/x.pdf", "Jane", "Smith")
gone("nas:/srv/nfs/Jane", "Jane")
kept("/config/wine//dosdevices/c:/ProgramData/Backblaze/bzdata")
gone("D:/Jane Smith/cv.docx", "Jane", "Smith")
gone("/run photos/Jane", "photos", "Jane")
kept("/config/wine/drive_c/Program Files/Backblaze/bzserv.exe")
kept("/config/wine/dosdevices/c:/ProgramData/Backblaze/bzdata/bzinfo.xml: not found")
kept("lrwxrwxrwx 1 app app 10 Jan 16 13:43 c: -> ../drive_c")
kept("cp /usr/lib/a.so:/usr/lib/b.so -> /config/wine", )
kept("see https://ca000.backblaze.com:443/api/clientversion.xml and http://localhost/x")

# --- Windows' folders and the client's are readable, a user's are not --------------------
kept(r"C:\windows\system32\svchost.exe -k LocalServiceNetworkRestricted")
kept(r"C:\Windows\syswow64\rundll32.exe setupapi,InstallHinfSection Wow64Install 128")
kept(r"ERROR: File C:\ProgramData\Backblaze\bzdata\bzupdates\clientversion.xml does not exist, error 1067")
kept(r"C:\Program Files (x86)\Backblaze\bzbui.exe")
kept(r'{"path": "C:\\Program Files\\Backblaze\\bzbuitray.exe", "code": 5}')
gone(r"C:\Program Files\Backblaze\bztransmit.exe -push D:\Jane Smith\cv.docx", "Jane", "Smith")
gone(r"C:\windows\notepad.exe,D:\Jane\cv.docx", "Jane")
gone(r"C:\Windows Photos\Jane\cv.docx", "Photos", "Jane")
gone(r"C:\ProgramData\Backblaze Jane\cv.docx", "Jane")
gone(r"C:\Windows\Temp\Jane Smith cv.docx", "Jane", "Smith")
gone(r"C:\Windows Photos.jpg", "Photos")
# A secret or an address inside a name is redacted first, and the rest of the
# name after the marker used to be published.
gone(r"D:\Mail\session_token=abc\Jane Smith\Taxes 2019.pdf", "Mail", "abc", "Jane", "Smith", "Taxes")
gone(r"D:\Web\callback&access_token=abc&user=Jane Smith.html", "abc", "Jane", "Smith")
gone(r"D:\Mail\jane@x.com Smith Taxes\Tax 2019.pdf", "jane", "Smith", "Tax")
gone("/drive_d/Jane/client_secret=foo bar/Smith Taxes.pdf", "Jane", "foo", "bar", "Smith", "Taxes")
gone("/jane@x.com Smith/Taxes.pdf", "jane", "Smith", "Taxes")
kept("/etc/passwd: Permission denied")
kept("/config/wine/drive_c/Program Files (x86)/Backblaze/bzserv.exe")
kept(r"C:\Program Files\Backblaze\x.exe token=abc", r"C:\Program Files\Backblaze\x.exe token=<redacted>")
gone(r"C:\WindowsJane\cv.docx", "Jane")
gone(r"C:\Users\Jane\cv.docx", "Jane")
gone(r"C:\Program Files\JaneApp\x.exe", "JaneApp")

# --- secrets by any name and in any shape ------------------------------------------------
gone("auth_token=abcDEF123456xyz", "abcDEF")
gone("access_token: abcDEF123456xyz", "abcDEF")
gone("client_secret=s3cr3tvalue", "s3cr3t")
gone("VNC_PASSWORD=hunter2", "hunter2")
gone("api_key=k3yvalue X-Api-Key: 0therkey", "k3yvalue", "0therkey")
gone('"hguid": "f00dfeedf00dfeed1234"', "f00dfeed")
gone('{"hguid":"f00dfeedf00d","num_threads":4}', "f00dfeed")
kept('{"hguid":"f00dfeedf00d","num_threads":4}', '"num_threads":4}')
gone(r'{\"token\":\"abc123\",\"n\":4}', "abc123")
kept(r'{\"token\":\"abc123\",\"n\":4}', r'\"n\":4}')
gone('"password": "correct horse \\"battery\\" staple", "x": 1', "correct", "horse", "battery", "staple")
gone("password='correct horse'", "correct", "horse")
gone("<bz_auth_token>4_0022abcdefg</bz_auth_token>", "0022abcdefg")
gone('<ns:apikey type="x">k3y value</ns:apikey>', "k3y", "value")
gone("Authorization: Bearer eyJhbGciOi.x.y", "eyJhbGciOi")
gone("curl -H 'Authorization: Basic amFuZTpwdw==' http://localhost/", "amFuZTpwdw")
kept("curl -H 'Authorization: Basic amFuZTpwdw==' http://localhost/", "' http://localhost/")
gone("sent bearer abcdefghij0123456789", "abcdefghij")
gone("Cookie: session=abc123; theme=dark", "abc123")
gone('"online_hostname": "JANE-PC", "n": 1', "JANE")
kept("WINE: switches WINE_SOCK_SEND_READY=1 WINE_SERVICE_TOKEN=1 WINE_OFD_LOCKS=0")
kept('"password": true, "salt": null, "token": 0')
kept("WINE: service token is off, so the client is pinned to 10.0.1.1069")
kept("Basic information about the token count, secrets kept, 3 tokens")

# --- addresses, and what only looks like one ---------------------------------------------
gone("connecting from 2a02:c7f:8e21:4400:1c2b:3dff:fe4e:5f60", "2a02", "5f60")
gone("connected 2a02:c7f:8e21:4400:1c2b:3dff:fe4e:5f60:443 ok", "2a02", "5f60")
gone("peer [2a02:c7f::5f60]:443, ip=fe80::1c2b:3dff, addr:fd00::12: refused", "2a02", "5f60", "fe80", "3dff", "fd00", "::12")
kept("peer [2a02:c7f::5f60]:443", "]:443")
gone("from ::ffff:192.168.1.42", "192.168")
kept("listening on [::1]:8099 and 127.0.0.1:8099 and :::80")
kept("2026-12-23 22:01:48.140 604 - bztransmit.cpp:277 [main()]: at 12:34:56, elapsed 01:02:03:04")
kept("BzFile::CloneBzVolFolder, a1::Clone, Abc::dec, std::add, version=10.0.4.1081, build 11.23")
kept("exit code 1067, GetLastError=2, err 0x80070005, HTTP 503")

# A minified log line can be a megabyte. The new patterns must not go quadratic on it.
import time as _time
for _what, _run in (("letters", "a" * 1000000), ("dotted", "a." * 500000), ("hex and colons", "a1:" * 300000),
                    ("slashes", "/usr/a" * 160000), ("system paths", "/usr/a " * 140000)):
    _t0 = _time.monotonic()
    for _name in ("RE_KEYVAL", "RE_ELEMENT", "RE_HEADER", "RE_IPV6", "RE_WINPATH", "RE_UNIXPATH", "RE_REMOTE"):
        if hasattr(bb, _name):
            getattr(bb, _name).sub("", _run)
    _took = _time.monotonic() - _t0
    ok(_took < 20, "a megabyte of %s takes %.1f s" % (_what, _took))

# --- what the collectors ask for ---------------------------------------------------------
_run_cmds, _run_was, _tails, _tail_was = [], bb.run, [], bb.tail_file
bb.run = lambda cmd: _run_cmds.append(cmd) or ""
bb.tail_file = lambda p, *a: _tails.append(p) or ""
os.environ["STARTUP_LOGFILE"] = "/config/startapp.log"
def _collect():
    del _run_cmds[:], _tails[:]
    for _n, _d, _producer in bb.build_items():
        if _n in ("container/os.txt", "container/disk.txt", "backblaze/startapp.log"):
            _producer()
try:
    _collect()
    ok(not any("uname -a" in c for c in _run_cmds) and any(c.startswith("uname -s") for c in _run_cmds),
       "the kernel is reported without the machine's name")
    _df = [c for c in _run_cmds if c.startswith("df")]
    ok(len(_df) == 1 and "--output=" in _df[0] and "source" not in _df[0] and _df[0].endswith("target"),
       "disk usage leaves out where each mount comes from: %r" % _df)
    ok(_tails == ["/config/startapp.log"], "the start-up log is read from STARTUP_LOGFILE: %r" % _tails)
    ok("STARTUP_LOGFILE=/config/startapp.log" in S(bb.collect_env()), "and the bundle says where it was")
    os.environ["STARTUP_LOGFILE"] = ""
    _collect()
    ok(_tails == ["/config/wine/dosdevices/c:/backblaze-wine-startapp.log"], "or from its usual place")
finally:
    bb.run, bb.tail_file = _run_was, _tail_was
    del os.environ["STARTUP_LOGFILE"]

# --- salt integrity ------------------------------------------------------------------
import tempfile as _tf
_sd = _tf.mkdtemp()
bb.SALT_FILE = os.path.join(_sd, ".bb-report-salt")
open(bb.SALT_FILE, "wb").close()                                   # 0-byte salt
s1, created = bb.load_salt()
ok(created and len(s1) == 16, "zero-length salt is rejected and regenerated")
os.chmod(bb.SALT_FILE, 0o666)                                      # flattened perms
s2, created = bb.load_salt()
ok(s2 == s1 and not created, "valid salt is kept across loads")
ok(oct(os.stat(bb.SALT_FILE).st_mode & 0o777) == "0o600", "mode re-tightened to 0600 on load")

# --- a root run must not lock the web page out of the salt ----------------------------
# `docker exec` is root and the web page's service is not. The owner is faked, as
# the suite may itself run as either.
import contextlib as _cl, io as _io
_st = os.stat(_sd)
class _Other:
    st_uid, st_gid = _st.st_uid + 1, _st.st_gid + 1
_config, _stat, _lchown, _chowned = bb.CONFIG, os.stat, os.lchown, []
bb.CONFIG = "/other-owner"
os.stat = lambda p, *a, **k: _Other if p == "/other-owner" else _stat(p, *a, **k)
os.lchown = lambda p, u, g: _chowned.append((os.path.basename(p), u, g))
try:
    bb.load_salt()
    ok((".bb-report-salt", _Other.st_uid, _Other.st_gid) in _chowned,
       "an existing salt is given back to the owner of /config")
    del _chowned[:]
    os.remove(bb.SALT_FILE)
    bb.load_salt()
    ok([c[1:] for c in _chowned] == [(_Other.st_uid, _Other.st_gid)] and _chowned[0][0].startswith(".bb-salt-"),
       "a new salt gets the owner of /config before it is moved into place")
finally:
    bb.CONFIG, os.stat, os.lchown = _config, _stat, _lchown

def run_main():
    """bb.main() with its stderr, or the exception it let out."""
    err = _io.StringIO()
    argv, sys.argv = sys.argv, ["bb-report"]
    try:
        with _cl.redirect_stderr(err), _cl.redirect_stdout(_io.StringIO()):
            return bb.main(), err.getvalue()
    except Exception as exc:
        return exc, err.getvalue()
    finally:
        sys.argv = argv

# A directory in its place cannot be read by root either, unlike a 0000 file.
_salt_file = bb.SALT_FILE
bb.SALT_FILE = os.path.join(_sd, "unreadable")
os.mkdir(bb.SALT_FILE)
rc, err = run_main()
bb.SALT_FILE = _salt_file
ok(rc == 1 and "unreadable" in err and "chown" in err and err.count("\n") == 1,
   "a salt that cannot be read is one clear line, not a traceback: %r" % (rc,))

# --- the salt must never escape ------------------------------------------------------
ok(bb.SALT_FILE not in " ".join(n for n, _, _ in bb.build_items()),
   "the salt file is not in the collection list")
ok(SALT.hex() not in S("salt=%s" % SALT.hex()), "a salt-shaped key/value is redacted")

# --- environment handling -------------------------------------------------------------
os.environ["VNC_PASSWORD"] = "supersecret"
os.environ["ENABLE_WATCHDOG"] = "true"
env = bb.collect_env()
ok("supersecret" not in env, "unknown environment variables are hidden")
ok("ENABLE_WATCHDOG=true" in env, "known settings are shown, being diagnostic")

# --- end to end: a real bundle must not contain the salt --------------------------------
tmp = tempfile.mkdtemp()
bb.CONFIG = tmp
bb.SALT_FILE = os.path.join(tmp, ".bb-report-salt")
bb.OUT_DIR = tmp
_lchown, _chowned = os.lchown, []
bb.CONFIG, _stat = "/other-owner", os.stat
os.stat = lambda p, *a, **k: _Other if p == "/other-owner" else _stat(p, *a, **k)
os.lchown = lambda p, u, g: _chowned.append(os.path.basename(p))
try:
    rc = bb.main()
finally:
    bb.CONFIG, os.stat, os.lchown = tmp, _stat, _lchown
zips = [f for f in os.listdir(tmp) if f.endswith(".zip")]
ok(rc == 0 and zips, "a bundle is produced")
ok(zips and zips[0] in _chowned, "and is given the owner of /config")
if zips:
    z = zipfile.ZipFile(os.path.join(tmp, zips[0]))
    blob = b"".join(z.read(n) for n in z.namelist())
    salt = open(bb.SALT_FILE, "rb").read()
    ok(salt not in blob and salt.hex().encode() not in blob,
       "the salt is absent from the produced bundle")
    ok(oct(os.stat(bb.SALT_FILE).st_mode & 0o777) == "0o600", "the salt file is not world readable")
    ok(b"Hash epoch" in z.read("README.txt"), "the bundle records its hash epoch")

print()
print("%d failures" % len(FAIL))
sys.exit(1 if FAIL else 0)
