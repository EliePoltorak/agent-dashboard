"""usage-history - record AI-seat usage over time and serve a local quota dashboard.

Each sample reads Claude seats' usage-cache[-fable].json (written by claude-rotate-proxy.py and the
rotator's own probes - sampling never probes a Claude seat), the Codex per-account rate-limit caches,
and, rarely, Grok (every 15 min, Cursor's Grok usage is the same xAI quota) over HTTPS. One line per sample goes to
.usage-history.jsonl and usage-dashboard.html is rewritten with the data inlined, so the page opens
from file:// with no server. The 'Claude usage dashboard' scheduled task runs --serve.

  usage-history.py             sample + render
  usage-history.py --render    render only
  usage-history.py --backfill [--days N]   rebuild past Claude history from .rotate-log.txt (default 7 days)
  usage-history.py --backtest            projection error of the Typical, 3h and 24h rates over the recorded history
  usage-history.py --serve [--port 8787]   local app: page, /api/data, POST /api/refresh, POST /api/switch, GET /api/switch, sampler thread
  usage-history.py --make-icons            write the app icons into <state dir>\\usage-app\\
  usage-history.py --selftest              run the checks
  any of these [--state-dir DIR]           the state folder, as QUOTA_STATE_DIR (the logon task passes it: a task does not inherit a shell's environment)

QUOTA_STATE_DIR, when set, redirects everything this script WRITES to that folder (seat caches are still
read from their real places). --state-dir wins over it (it is also copied into QUOTA_STATE_DIR, though no child reads that today).

shortcut: a seat that is used elsewhere (the desktop app, the VM) only updates when something
probes it (a rotation, /seats, --status), so its line moves in steps; add probing only if the
steps hide real burn.
"""
import bisect
import contextlib
import glob
import hashlib
import http.client
import http.server
import json
import math
import os
import re
import secrets
import shutil
import socket
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

try:
    import dashboard_settings          # the Settings panel (dashboard_settings.py + settings.js); the page works without it, but shows no Codex addresses
except ImportError:
    dashboard_settings = None

HOME = os.path.expanduser("~")
ROOT = os.path.join(HOME, ".claude-cli-accounts")


def state_arg(argv):
    """The folder given by --state-dir DIR, else None. Read before any path is derived, so it moves every file QUOTA_STATE_DIR does."""
    i = argv.index("--state-dir") + 1 if "--state-dir" in argv else 0
    return argv[i] if 0 < i < len(argv) and argv[i] and not argv[i].startswith("--") else None


if state_arg(sys.argv):
    os.environ["QUOTA_STATE_DIR"] = state_arg(sys.argv)       # so a child that reads QUOTA_STATE_DIR (none today: rotator-sync gets --state) sees the same folder
STATE = os.environ.get("QUOTA_STATE_DIR") or ROOT
HIST = os.path.join(STATE, ".usage-history.jsonl")
EMAILS = os.path.join(STATE, ".usage-emails.json")
PCACHE = os.path.join(STATE, ".usage-providers.json")     # grok/gemini last result, provider emails and notes
APPLOG = os.path.join(STATE, ".usage-app-log.txt")
OUT = os.path.join(STATE, "usage-dashboard.html")
ICONS = os.path.join(STATE, "usage-app")
HERE = os.path.dirname(os.path.abspath(__file__))
KEEP_DAYS = 35
WEEK = 7 * 86400
DAY = 86400
WINDOWS = (1, 3, 6, 24)     # hours of history a burn rate is measured over
BUCKET = 900                # hist is thinned to one point per 15 minutes
DRIFT_EVERY = 6 * 3600      # rotator-sync --check runs at most this often
DRIFT_RETRY = 1800          # ... and this soon after a check that failed
CARRY_MAX = 3600            # a failed read keeps a seat's last good reading in the graph, burn and profile only this long after it was read (carry_good)
PY = ["py", "-3"]
IDLE_PRIORITY_CLASS = 0x40
BELOW_NORMAL_PRIORITY_CLASS = 0x4000   # --serve only: above the Idle test and build runs agents start, still below the desktop
THREAD_PRIORITY_NORMAL = 0
CHILD_FLAGS = 0x08000000 | IDLE_PRIORITY_CLASS if os.name == "nt" else 0     # every child: no console window, Idle CPU priority (Below Normal under --serve: raise_priority)
DETACH_FLAGS = (CHILD_FLAGS | 0x00000008 | 0x00000200) if os.name == "nt" else 0     # the restarted server: CHILD_FLAGS plus DETACHED_PROCESS and CREATE_NEW_PROCESS_GROUP: it has no console and is not in this process's Ctrl-C group. That does not take it out of a job object
BREAKAWAY_FLAG = 0x01000000 if os.name == "nt" else 0     # CREATE_BREAKAWAY_FROM_JOB: the one flag that controls job membership. popen_detached adds it; a job that forbids breakaway refuses it (access denied) and the server is started without it
BOUND_GRACE = 1.0           # run_bounded: how long output still held by a grandchild's copy of the pipe is waited for once the child itself is done


def _kill_tree(p):
    """Kill the process we started and everything it started: taskkill /T on Windows (by OUR pid only), the process group on POSIX (start_new_session)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=10, creationflags=CHILD_FLAGS)
        else:
            import signal
            os.killpg(p.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        p.kill()
    except OSError:
        pass


def run_bounded(argv, timeout, text=False, **kw):
    """subprocess.run(argv, capture_output=True, timeout=timeout) that does not wait on the pipes after the child is gone. On Windows run() waits for the pipes to
    close after it kills the child, and a grandchild (npm's claude.cmd -> node) holding a copy of the pipe keeps them open. Here the output is read by threads: on a
    timeout the tree of OUR pid is killed and subprocess.TimeoutExpired raised; a child that finished but whose grandchild still holds the pipe returns what was read
    so far after BOUND_GRACE s. Not exact: after a timeout it also waits for the kill (taskkill, up to 10 s) and for the child to exit (up to 5 s), then BOUND_GRACE
    for the readers, so the worst case is about timeout + 16 s. -> CompletedProcess (str output with text=True)."""
    p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=os.name != "nt", **kw)
    bufs = [[], []]

    def pump(f, buf):
        try:
            while True:
                b = f.read1(65536)
                if not b:
                    return
                buf.append(b)
        except (OSError, ValueError):
            pass
    ts = [threading.Thread(target=pump, args=(f, b), daemon=True) for f, b in zip((p.stdout, p.stderr), bufs)]
    for t in ts:
        t.start()
    timed_out = False
    try:
        p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(p)
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    end = time.monotonic() + BOUND_GRACE
    for t in ts:
        t.join(max(0.0, end - time.monotonic()))     # a still-blocked reader is abandoned (daemon thread), never joined unbounded or closed
    out, err = b"".join(bufs[0]), b"".join(bufs[1])
    if timed_out:
        raise subprocess.TimeoutExpired(argv, timeout, out, err)
    if text:
        out, err = out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
    return subprocess.CompletedProcess(argv, p.returncode, out, err)


def _kernel32():
    """kernel32 with the priority calls' prototypes (a private instance, so nothing else's prototypes change). Windows only."""
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32")
    k.GetCurrentProcess.restype = wintypes.HANDLE
    k.SetPriorityClass.argtypes, k.SetPriorityClass.restype = (wintypes.HANDLE, wintypes.DWORD), wintypes.BOOL
    k.GetPriorityClass.argtypes, k.GetPriorityClass.restype = (wintypes.HANDLE,), wintypes.DWORD
    k.GetCurrentThread.restype = wintypes.HANDLE
    k.SetThreadPriority.argtypes, k.SetThreadPriority.restype = (wintypes.HANDLE, ctypes.c_int), wintypes.BOOL
    k.GetThreadPriority.argtypes, k.GetThreadPriority.restype = (wintypes.HANDLE,), ctypes.c_int
    return k


STARTED_AT = None           # (class, thread level) this process had before lower_priority first ran: what the launcher (the task) gave it


def lower_priority():
    """This process at Idle CPU priority on Windows, whoever started it: a one-shot run never competes with the desktop. --serve then raises itself (raise_priority).
    The first call records the class and thread level it found, so --serve can log what the task started it at."""
    global STARTED_AT
    if os.name == "nt":
        k = _kernel32()
        if STARTED_AT is None:
            STARTED_AT = (k.GetPriorityClass(k.GetCurrentProcess()), k.GetThreadPriority(k.GetCurrentThread()))
        k.SetPriorityClass(k.GetCurrentProcess(), IDLE_PRIORITY_CLASS)


def raise_priority():
    """--serve only: this process and every child it starts at Below Normal. At Idle the page and Refresh queue behind every Idle test and build run on a busy machine (minutes).
    The calling thread (it runs the accept loop) goes to normal thread priority too: a task registered before priority 6 (at 10) starts it at a lower thread level, which the class change alone does not undo.
    Returns a line for the app log saying where the server ended up and what it was started at ("" off Windows): a refused raise, or a task still
    registered at 10 (started at class 0x40), leaves a trace."""
    global CHILD_FLAGS
    if os.name != "nt":
        return ""
    k = _kernel32()
    was = STARTED_AT or (k.GetPriorityClass(k.GetCurrentProcess()), k.GetThreadPriority(k.GetCurrentThread()))
    ok = bool(k.SetPriorityClass(k.GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS)) & bool(k.SetThreadPriority(k.GetCurrentThread(), THREAD_PRIORITY_NORMAL))
    CHILD_FLAGS = 0x08000000 | BELOW_NORMAL_PRIORITY_CLASS
    return "serve priority: class %#x, thread %d (started at class %#x, thread %d)%s" % (k.GetPriorityClass(k.GetCurrentProcess()), k.GetThreadPriority(k.GetCurrentThread()),
                                                                                         was[0], was[1], "" if ok else "; a raise was REFUSED, so the server may still compete with Idle runs")


BUCKET5 = 300               # imported history keeps one point per 5 minutes
GROK_EVERY, SAMPLE_EVERY = 900, 300

# the usage payload's quotas -> (window id, label, default period s); used_ratio is read as a 0-1 fraction, as Kimi Code's own /usage does
KIMI_WINDOWS = (("limit_5h", "s", "5-hour", 18000), ("limit_7d", "w", "Weekly", WEEK), ("limit_month_total", "m", "Monthly", 30 * DAY), ("limit_month_code", "c", "Monthly (coding)", 30 * DAY))

# provider id -> (name, [(window id, window label, default period s)], [(limit window id, limit label)])
PROVIDERS = {
    "claude": ("Claude", [("s", "5-hour", 18000), ("w", "Weekly", WEEK), ("f", "Fable weekly", WEEK)],
               [("w", "All models"), ("f", "Fable")]),
    "codex": ("Codex", [("s", "5-hour", 18000), ("w", "Weekly", WEEK)], [("w", "Weekly")]),
    "grok": ("xAI", [("w", "Weekly", WEEK)], [("w", "Weekly credits")]),
    "gemini": ("Gemini", None, None),      # its windows are whatever the language server reports
    "muse": ("Muse (Meta)", [("s", "5-hour", 18000), ("w", "Weekly", WEEK)], [("s", "5-hour"), ("w", "Weekly")]),     # Muse Code, the muse terminal CLI (not the muse.ai agent)
    "kimi": ("Kimi", [(w, lbl, per) for _, w, lbl, per in KIMI_WINDOWS], [(w, lbl) for _, w, lbl, _ in KIMI_WINDOWS]),     # Kimi Code (the kimi terminal CLI): 5-hour and weekly, plus the monthly caps when the plan has them
}
BADGE = {"cli": "CLI", "app": "App"}     # which seat is in use: the key under a provider's "inUse" -> the pill on the seat
PROVIDER_NOTE = {"grok": "Cursor's Grok usage counts against this same xAI quota."}


def _f(x):
    """x as a finite float, else None: a NaN or infinity read from a log or cache is treated as missing, never stored or converted with int()."""
    try:
        v = float(x)
    except (TypeError, ValueError, OverflowError):
        return None
    return v if math.isfinite(v) else None


def say(*a):
    if sys.stdout:          # pythonw has no stdout
        print(*a)


def seats_of(rec, pid):
    """One record's per-account windows for a provider (Claude lives under the v1 key "s")."""
    return rec.get("s" if pid == "claude" else pid) or {}


# ---------------------------------------------------------------- readers

def read_seat(label):
    """Latest usage for one seat from its cache files, or None when it has no good reading."""
    rows = []
    statuses = []
    for suf in ("", "-fable"):
        try:
            with open(os.path.join(ROOT, label, "usage-cache%s.json" % suf), encoding="utf-8-sig") as fh:
                c = json.load(fh)
        except (OSError, ValueError):
            continue
        d = c.get("data") or {}
        if d.get("ok") and d.get("access", "ok") == "ok":
            rows.append((c.get("ts") or 0, d))
            for observation in (c, c.get("fable_cap")):
                data = observation.get("data") if isinstance(observation, dict) else None
                if isinstance(data, dict) and data.get("ok") and data.get("oi7_stat"):
                    at = _f(observation.get("observed_ms")) or 1000 * (_f(observation.get("ts")) or 0)
                    if at <= time.time() * 1000:
                        statuses.append((at, data["oi7_stat"], _f(data.get("oi7_reset"))))
    if not rows:
        return None
    rows.sort(key=lambda r: r[0])
    # The newest read that MEASURED the session or weekly window wins for both. A probe that got a non-2xx with no usage headers
    # (a Fable 500, say) is cached as ok, but it measured nothing, so it must not blank the Haiku reading; with no measurement at all,
    # the newest read still supplies its statuses, as before.
    ts, d = next((r for r in reversed(rows) if _f(r[1].get("s5_util")) is not None or _f(r[1].get("w7_util")) is not None), rows[-1])
    fts, fab = next((r for r in reversed(rows) if _f(r[1].get("oi7_util")) is not None), (None, {}))      # Fable has its own row, which can be much older than the Haiku one (the watcher stops probing it below its arming threshold)
    # A newer status-only response supersedes the status, never the measured value or age.
    _, ft, status_reset = max(statuses, key=lambda row: row[0]) if statuses else (0, fab.get("oi7_stat"), _f(fab.get("oi7_reset")))
    return {"ts": ts, "s": _f(d.get("s5_util")), "sr": _f(d.get("s5_reset")),
            "w": _f(d.get("w7_util")), "wr": _f(d.get("w7_reset")),
            "f": _f(fab.get("oi7_util")), "fr": _f(fab.get("oi7_reset")),
            "st": d.get("s5_stat"), "wt": d.get("w7_stat"), "ft": ft, "fStatusReset": status_reset, **({"fts": fts} if fts else {})}      # the API's own status per window: allowed, allowed_warning, rejected; fts is the time of the read Fable came from


def _read(path):
    """A small text file's content, trimmed; '' when it cannot be read."""
    try:
        with open(path, encoding="utf-8-sig") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def app_seat(app_root=None, appdata=None):
    """The seat the Claude desktop app is on, as Get-AppSeatLabel in claude-cli-account.ps1 finds it: %APPDATA%\\Claude\\config.json's lastKnownAccountUuid
    matched against <seat>/owner-uuid.txt (or `uuid=<id>` in meta.txt) under ~/.claude-app-seats, else that folder's .active. Read-only; None when unknown."""
    app_root = app_root or os.path.join(HOME, ".claude-app-seats")
    appdata = appdata or os.environ.get("APPDATA")
    uuid = ""
    if appdata:
        try:
            with open(os.path.join(appdata, "Claude", "config.json"), encoding="utf-8-sig") as fh:
                uuid = str(json.load(fh).get("lastKnownAccountUuid") or "")
        except (OSError, ValueError, AttributeError):
            pass
    if uuid:
        for d in sorted(glob.glob(os.path.join(app_root, "*"))):
            if os.path.basename(d).startswith(".") or not os.path.isdir(d):
                continue
            if _read(os.path.join(d, "owner-uuid.txt")) == uuid or "uuid=" + uuid in _read(os.path.join(d, "meta.txt")):
                return os.path.basename(d)
    return _read(os.path.join(app_root, ".active")) or None


def in_use(cli_root=None, app_root=None, appdata=None, codex_dir=None):
    """{provider: {"cli": seat, "app": seat}} for the seats in use right now (a missing one is left out). Claude: the CLI's ~/.claude-cli-accounts/.active
    and the desktop app's seat. Codex: the desktop app and the CLI share ~/.codex/auth.json, so only "app", the label in ~/.codex/.active-account."""
    out = {"claude": {}, "codex": {}}
    cli = _read(os.path.join(cli_root or ROOT, ".active"))
    app = app_seat(app_root, appdata)
    cx = _read(os.path.join(codex_dir or os.path.join(HOME, ".codex"), ".active-account"))
    for prov, k, v in (("claude", "cli", cli), ("claude", "app", app), ("codex", "app", cx)):
        if v:
            out[prov][k] = v
    return out


def read_claude():
    seats = {}
    try:
        names = sorted(os.listdir(ROOT))
    except OSError:
        return seats        # no seats folder (yet, or any more): no Claude data, but the other providers are still recorded
    for name in names:
        d = os.path.join(ROOT, name)
        if name[:1] in "._" or not os.path.isdir(d) or not glob.glob(os.path.join(d, "usage-cache*.json")):
            continue    # only a folder that holds a usage cache is a seat
        seats[name] = read_seat(name) or {"ok": False, "note": "no usable reading"}
    return seats


def parse_codex(c):
    """One rate-limits cache -> seat dict or None. 10080 min is the weekly window, 300 the 5-hour.
    Banked resets, when the cache carries them (the statusband caches and rate-limits-survey.json share the shape):
    availableCount -> seat["banked"], credits [{title, expiresAt}] -> seat["bankedList"] (only those with an expiry; the count can be larger)."""
    seat = {"ts": int((_f(c.get("fetchedAt")) or 0) / 1000)}
    for part in ("primary", "secondary"):
        p = c.get(part)
        if not isinstance(p, dict):
            continue
        wid = {10080: "w", 300: "s"}.get(int(_f(p.get("windowDurationMins")) or 0))
        used, reset = _f(p.get("usedPercent")), _f(p.get("resetsAt"))
        if wid and used is not None:
            seat[wid], seat[wid + "r"], seat[wid + "p"] = used / 100, reset, 604800 if wid == "w" else 18000
    if len(seat) > 1:
        n = _f(c.get("availableCount"))
        if n is not None and n >= 0:
            seat["banked"] = int(n)
            cr = c.get("credits")
            seat["bankedList"] = sorted(({"title": str(x.get("title") or "Reset"), "expiresAt": int(e)} for x in (cr if isinstance(cr, list) else [])
                                         if isinstance(x, dict) and (e := _f(x.get("expiresAt"))) is not None), key=lambda x: x["expiresAt"])
    return seat if len(seat) > 1 else None


def _codex_caches(d):
    for fn in glob.glob(os.path.join(d, "cache-statusband-codex", "rate-limits*.json")):
        try:
            with open(fn, encoding="utf-8-sig") as fh:
                c = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(c, dict):
            yield c


def _newer(c, old):
    return old is None or (_f(c.get("fetchedAt")) or 0) > (_f(old.get("fetchedAt")) or 0)


def codex_homes_gone(cdir=None):
    """True when there is provably no saved Codex home: the homes folder is missing, or lists with no folder in it (.removed and .pending, which the Settings panel keeps there, are not homes). A folder that cannot be listed
    (locked by a sync or a scanner for a moment) is not proof, so False: glob() swallows that error and would otherwise read as "every home removed"."""
    homes = os.path.join(cdir or os.path.join(HOME, ".codex"), "homes")
    try:
        return not any(os.path.isdir(os.path.join(homes, e)) for e in os.listdir(homes) if not e.startswith("."))
    except FileNotFoundError:
        return True
    except OSError:
        return False


def read_codex(cdir=None, sink=None, logins=None):
    """({label: seat}, {label: email}); never runs node or the network. Seats come from the local caches, addresses from each home's login as it is now, never a cache.
    A cache that names another address than the home's login is the account the home held before: it counts for the home that
    holds that account now, if any, and never for this one. (Older readings of the old account in the history are kept out by the seat's "lg": see codex_logins.)
    A login that cannot be read now (signed out, or caught mid-rewrite) is taken to be the one last seen: `logins`, codex_logins' map (None: the
    provider cache's, or none for a given cdir). That address is only compared, never returned.
    A cache that names no address (a survey saved by an older codex-cli-account.ps1) is judged by its time: one fetched before the home's last change of
    account was first seen (or any, when `logins` shows that the change is new) is not the home's; with no change known it counts as the home's.
    `sink`, when given, collects (label, cache) for every cache that counts for a label, the older ones too.
    A home with no auth.json and no reading from any source reads "no saved login on this PC".
    Each home's own caches, plus the active login's (<cdir>/cache-statusband-codex), whose label is X of its
    identityKey "seat:X" when X is a home (not one signed in to, or last seen with, another address), else the home whose login has the same address (for a home whose login gives none:
    the one last seen with it, or, never seen with any, whose caches name it). Newest fetchedAt wins."""
    if logins is None:
        logins = {} if cdir else codex_logins(load_pcache(), {}, time.time())
    cdir = cdir or os.path.join(HOME, ".codex")
    best, by_email = {}, {}
    login, emails, foreign = {}, {}, []        # foreign: caches in a home's folder that are of the account it held before
    read_email = getattr(dashboard_settings, "codex_email", None)      # None: no module, or an older copy beside this file
    homes = sorted(glob.glob(os.path.join(cdir, "homes", "*")))
    for d in homes:
        email = read_email(d) if read_email else ""
        if email:
            emails[os.path.basename(d)] = email
            by_email.setdefault(email.lower(), os.path.basename(d))
    known = dict(emails)
    for label in map(os.path.basename, homes):      # after every live login: an account that is in another home now is that home's
        last = (logins.get(label) or {}).get("email")
        if last and label not in emails:
            known[label] = last
            by_email.setdefault(last.lower(), label)

    def other_account(c, label):
        named, seen = str(c.get("accountEmail") or "").lower(), logins.get(label) or {}
        if named:
            return label in known and named != known[label].lower()
        if seen.get("email") and label in known and seen["email"].lower() != known[label].lower():
            return True                                # the change is first seen now: whatever is here was fetched before it
        return (_f(c.get("fetchedAt")) or 0) / 1000 < (seen.get("since") or 0)

    for d in homes:
        label = os.path.basename(d)
        login[label] = os.path.isfile(os.path.join(d, "auth.json"))
        best[label] = None
        for c in _codex_caches(d):
            if other_account(c, label):
                foreign.append(c)
                continue
            if sink is not None:
                sink.append((label, c))
            if c.get("accountEmail") and label not in known:
                by_email.setdefault(str(c["accountEmail"]).lower(), label)
            if _newer(c, best[label]):
                best[label] = c
    for c in list(_codex_caches(cdir)) + foreign:
        m = re.fullmatch(r"seat:(.+)", str(c.get("identityKey") or ""))
        label = m.group(1) if m and m.group(1) in best else None
        if label and other_account(c, label):
            label = None
        label = label or by_email.get(str(c.get("accountEmail") or "").lower())
        if label and sink is not None:
            sink.append((label, c))
        if label and _newer(c, best[label]):
            best[label] = c
    seats = {}
    for label, c in best.items():
        seat = parse_codex(c) if c else None
        seats[label] = seat or {"ok": False, "note": "no usage cached yet" if login[label] else "no saved login on this PC"}
    return seats, emails


def codex_logins(cache, emails, now):
    """{label: {"email": address, "since": t}} of the Codex homes: the account each was last seen signed in to, and when a change of account was first seen (no "since":
    never). It lives in the provider cache. sample() puts "since" on the home's seat as "lg", a time and never an address, and of_login then keeps
    every reading of the account before it off the seat. A home whose address cannot be read now (signed out, removed) keeps its entry, so the next login is still compared."""
    shown = (cache.get("emails") or {}).get("codex") or {}
    out = dict({label: {"email": e} for label, e in shown.items() if e}, **(cache.get("codex_login") or {}))       # no entry yet: the address shown so far
    for label, email in emails.items():
        e = out.get(label) or {}
        was = e.get("email")
        since = int(now) if was and was.lower() != email.lower() else e.get("since")
        out[label] = dict({"email": email}, **({"since": since} if since else {}))
    return out


def of_login(x, lg):
    """Whether reading `x` is of the login a seat has had since `lg` (None: it never changed): recorded under that login, or measured since.
    `lg` is when the change was first seen, so a session-log point or saved record from between the sign-in and the next sample is left out too: nothing in it says whose it is.
    (A usage cache is judged in read_codex instead, by the address it names, or by its time when it names none, and sample() gives its reading the seat's `lg`; when the change was forgotten, see newest_codex.
    read_live() sets "lg" too, on a seat whose address differs from the one before.)"""
    return not lg or x.get("lg") == lg or (x.get("ts") or 0) >= lg


def _norm_iso(s):
    """An ISO timestamp in the one shape every Python 3.10+ fromisoformat takes: a trailing Z as +00:00, and a fraction of exactly 6 digits (3.10 takes only
    3 or 6, and 3.11+ would take any): short ones are padded, long ones (protobuf nanos) trimmed. Anything not a string is returned as it is."""
    if not isinstance(s, str):
        return s
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    return re.sub(r"\.(\d+)", lambda m: "." + m.group(1).ljust(6, "0")[:6], s)


def _fromiso(s):
    """datetime.fromisoformat through _norm_iso, so a trailing Z and a fraction of any length parse on Python 3.10 (the README's floor) as on 3.11+.
    Raises what fromisoformat raises."""
    from datetime import datetime
    return datetime.fromisoformat(_norm_iso(s))


def parse_grok(j):
    """Billing response -> seat dict, or None when the shape is not the expected one."""
    try:
        cfg = j["config"]
        cp = cfg["currentPeriod"]
        start, end = (_fromiso(cp[k]).timestamp() for k in ("start", "end"))
        used = _f(cfg["creditUsagePercent"])
    except (KeyError, TypeError, ValueError):
        return None
    if used is None:
        return None
    return {"w": used / 100, "wr": int(end), "wp": int(end - start)}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def http_json(req, timeout=10):
    """(status, parsed json or None). Redirects are not followed; the caller's headers never leave the host."""
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8"))     # an error body says why (a 403 scope refusal, say)
        except (OSError, ValueError):
            return e.code, None
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as e:      # HTTPException: a malformed reply (BadStatusLine) is not an OSError
        return 0, str(type(e).__name__)


def _bad(code, what):
    return "HTTP %s" % code if code else "network error (%s)" % what


def fetch_grok(now):
    """-> (seat, email) from one live GET. Never logs or returns the key."""
    try:
        with open(os.path.join(HOME, ".grok", "auth.json"), encoding="utf-8-sig") as fh:
            a = next(iter(json.load(fh).values()))
        key, email = a["key"], a.get("email")
    except (OSError, ValueError, KeyError, StopIteration, AttributeError, TypeError):      # TypeError: the first value in auth.json is not an object
        return {"ok": False, "note": GROK_SIGNED_OUT}, None
    req = urllib.request.Request("https://cli-chat-proxy.grok.com/v1/billing?format=credits",
                                 headers={"Authorization": "Bearer " + key})
    code, j = http_json(req)
    if code in (401, 403):
        return {"ok": False, "note": "sign-in expired: run grok to sign in again"}, email
    seat = parse_grok(j) if code == 200 else None
    if not seat:
        return {"ok": False, "note": "Grok usage unavailable (%s)" % (_bad(code, j) if code != 200 else "unexpected response")}, email
    seat["ts"] = int(now)
    return seat, email


MUSE_SCRIPT, MUSE_EVERY = os.path.join(HERE, "muse_usage_for_dashboard.py"), 300
_MUSE_LOAD_LOCK = threading.Lock()
_muse_helper = None


MUSE_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def muse_redact(text):
    """An account address in the CLI's text never goes into a note (the page and the history are shared)."""
    return MUSE_EMAIL.sub("<email>", text)


MUSE_RELATIVE = re.compile(r"\b(?:in|after|within)\s|\b(?:today|tonight|tomorrow)\b|(?<![\d.,])\d+(?:[.,]\d+)?\s*(?:s|secs?|seconds?|m|mins?|minutes?|h|hrs?|hours?|d|days?|w|wks?|weeks?)(?![a-z])|\b(?:an?|a\s+few|a\s+couple\s+of|less\s+than\s+an?)\s+(?:sec|second|min|minute|hour|day|week)s?\b|\b(?:soon|now|momentarily|shortly|imminently)\b|\b(?:next|this)\s+(?:week|month|hour)\b|\bend\s+of\s+(?:the\s+)?(?:day|week)\b|\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\s+(?:sec|second|min|minute|hour|day|week)s?\b", re.I)     # relative reset text anywhere in it ("11:40 PM (in 46m)", "3 PM tomorrow"): stale as soon as it is written


def muse_seat(j, now):
    """Convert a Muse reading to a seat. Structured resets are epoch milliseconds."""
    if not isinstance(j, dict):
        return {"ok": False, "note": "Muse usage unavailable (no readable result)"}
    if not j.get("ok"):
        return {"ok": False, "note": muse_redact(str(j.get("error") or "Muse usage unavailable"))[:300]}
    seat = {"ts": int(now)}
    for key, prefix in (("s", "five_hour"), ("w", "weekly")):
        used = j.get(prefix + "_used_percent")
        v = _f(used)
        if v is not None and not isinstance(used, bool) and 0 <= v <= 100:
            seat[key] = v / 100
            reset = j.get(prefix + "_resets_at_ms")
            secs = j.get(prefix + "_resets_in_s")
            if type(reset) is int and reset > 0:
                seat[key + "r"] = reset // 1000
            elif type(secs) is int and 0 < secs <= (6 * 3600 if key == "s" else 8 * DAY):
                seat[key + "r"] = int(now) + secs
    if "s" not in seat and "w" not in seat and j.get("allowance_reason") == "server_sent_no_usage":
        seat["note"] = "Idle: no usage reported yet (server_sent_no_usage)"      # an idle account, not a failure: the page shows its 5-hour card as "—"
        seat["idle"] = True
        return seat
    if "s" not in seat and "w" not in seat:
        first = muse_redact(next((ln.strip() for ln in str(j.get("raw") or "").splitlines() if ln.strip()), ""))[:120]     # what the CLI actually said, so a format change or a login prompt is visible
        return {"ok": False, "note": muse_redact("Muse usage not recognised: " + " ".join(str(x) for x in j.get("parse_notes") or []))[:300] + (" | " + first if first else "")}
    if isinstance(j.get("tier"), str) and j["tier"]:
        tier = j["tier"] if not MUSE_RELATIVE.search(j["tier"]) else " · ".join(x.strip() for x in re.split(r"[·,;|()]", j["tier"]) if x.strip() and not MUSE_RELATIVE.search(x))      # "Pro · renews in 3 days": a relative part would go stale in the kept plan note
        if tier:
            seat["plan"] = muse_redact(tier)[:60]       # an address in the tier text never reaches the history or the page note
    resets = ["%s resets %s" % (n, j[f]) for n, f, k in (("5-hour", "five_hour_resets_at", "s"), ("Weekly", "weekly_resets_at", "w"))
              if isinstance(j.get(f), str) and j[f] and k + "r" not in seat and not MUSE_RELATIVE.search(j[f])]     # a reset already turned into sr/wr, or any relative one whether or not the window has a value, would go stale as text
    if resets or j.get("parse_notes"):
        seat["note"] = muse_redact(" · ".join(resets + [str(x) for x in j.get("parse_notes") or []]))[:400]     # reset text and parse notes can quote the CLI: redact the whole joined note before the cut
    return seat


def sweep_stale(folder, prefix, max_age=3600):
    """Best effort: delete the files in `folder` whose name starts with `prefix` and that were last written more than `max_age` s ago (a server killed mid-read leaves its temp file)."""
    try:
        for name in os.listdir(folder):
            path = os.path.join(folder, name)
            try:
                if name.startswith(prefix) and time.time() - os.path.getmtime(path) > max_age:
                    os.remove(path)
            except OSError:
                pass
    except OSError:
        pass


def load_muse_collector():
    """Keep the adjacent helper's version cache until its source changes; lock the load, never its provider I/O."""
    global _muse_helper
    path = MUSE_SCRIPT
    with _MUSE_LOAD_LOCK:
        stat = os.stat(path)
        key = path, stat.st_ino, stat.st_size, stat.st_mtime_ns
        if _muse_helper is None or _muse_helper[0] != key:
            # runpy swaps process-wide argv[0] and a temporary module; the server can restart during this load.
            # Use this exact source, not a timestamp-rounded .pyc, in a private, non-__main__ namespace.
            ns = {"__name__": "_usage_history_muse_helper", "__file__": path, "__package__": ""}
            with open(path, "rb") as source:
                body = source.read()
            exec(compile(body, path, "exec", dont_inherit=True), ns)
            _muse_helper = key, ns["collect_usage"]
        return _muse_helper[1]


def muse_email():
    """The address of the login Muse Code holds now (that one field of its own auth.json, read-only), or None. Never logged."""
    path = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config"), "muse", "auth.json")
    try:
        with open(path, encoding="utf-8-sig") as fh:
            e = json.load(fh)["providers"]["meta"]["user_email"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return e if isinstance(e, str) and e else None


def fetch_muse(now):
    """Read Muse allowance with the dashboard's process timeout and child priority."""
    exe = (os.name == "nt" and (shutil.which("muse.exe") or shutil.which("muse.cmd"))) or shutil.which("muse")
    if not exe:
        return None, None       # Muse Code is not installed: no account, so no tab and no count
    if not os.path.isfile(MUSE_SCRIPT):
        return {"ok": False, "note": "muse_usage_for_dashboard.py is missing next to usage-history.py"}, None
    collect_usage = load_muse_collector()

    def run_muse(argv, **kwargs):
        return run_bounded(argv, creationflags=CHILD_FLAGS, **kwargs)

    _, reading = collect_usage(exe, timeout=30, run=run_muse)
    if str(reading.get("error", "")).startswith("Muse usage unavailable. not_logged_in"):
        return {"ok": False, "note": MUSE_SIGNED_OUT}, None
    # Relative resets run from the CLI reading, which can be well after sample start.
    return muse_seat(reading, time.time()), muse_email()


KIMI_EVERY = 300
KIMI_SIGNED_OUT = "Kimi isn't signed in — open Kimi and log in"
KIMI_EXPIRED = "Kimi sign-in has expired — open Kimi to refresh it"
KIMI_BASES = {"mainland-cn": "https://api.kimi.com/coding/v1", "global": "https://api.kimi.ai/coding/v1"}      # what Kimi Code itself uses per region (its `region` file)


def kimi_home():
    return os.environ.get("KIMI_CODE_HOME") or os.path.join(HOME, ".kimi-code")


def kimi_installed(home=None, which=None):
    """Kimi Code is installed: `kimi` on PATH, or its own bin folder in the Kimi home (the installer does not always touch PATH)."""
    return bool((which or shutil.which)("kimi")) or os.path.isfile(os.path.join(home or kimi_home(), "bin", "kimi.exe" if os.name == "nt" else "kimi"))


def kimi_login_stamp(home=None):
    """The login file's time and size: unchanged means the same login, so the same account. None when there is no file."""
    try:
        st = os.stat(os.path.join(home or kimi_home(), "credentials", "kimi-code.json"))
    except OSError:
        return None
    return "%d:%d" % (st.st_mtime_ns, st.st_size)


def kimi_token(now, home=None):
    """-> ("ok", access token) | ("expired", None) | ("none", None): Kimi Code's own saved login, <home>/credentials/kimi-code.json (its file token store:
    access_token, refresh_token, expires_at in epoch seconds), read by that name and no other file in the folder (a newer *.json there could be another service's token,
    which must never be sent to Kimi's host): absent, unreadable or empty (a revoked login) is "none", expired is "expired". Never logged.
    shortcut: an expired token is NOT refreshed here. Kimi's refresh replaces the refresh token, so refreshing without writing the file back would sign the CLI out and
    writing the CLI's credential is not this dashboard's job; Kimi Code refreshes it itself the next time it runs. Upgrade only if a stale login turns out common."""
    try:
        with open(os.path.join(home or kimi_home(), "credentials", "kimi-code.json"), encoding="utf-8-sig") as fh:
            t = json.load(fh)
    except (OSError, ValueError):
        return "none", None
    a, exp = (t.get("access_token") if isinstance(t, dict) else None), _f(t.get("expires_at")) if isinstance(t, dict) else None
    if not isinstance(a, str) or not a:
        return "none", None
    return ("ok", a) if exp is None or exp > now + 30 else ("expired", None)


def kimi_base(home=None):
    """Kimi Code's API base: KIMI_CODE_BASE_URL when set, else by the region file (global -> api.kimi.ai, anything else -> api.kimi.com).
    None when the override is not https: the saved bearer token then goes nowhere (not in clear, and not to the official host either, since it may be the custom service's).
    shortcut: a login made against a custom host (a scoped token) is treated like the default one."""
    env = os.environ.get("KIMI_CODE_BASE_URL")
    if env:
        return env.rstrip("/") if env.lower().startswith("https://") else None
    try:
        with open(os.path.join(home or kimi_home(), "region"), encoding="utf-8") as fh:
            return KIMI_BASES.get(fh.read().strip(), KIMI_BASES["mainland-cn"])
    except OSError:
        return KIMI_BASES["mainland-cn"]


def kimi_seat(j, now):
    """GET {base}/usages -> seat dict with one window per quota that has a usable used_ratio, or None when the shape is not the expected one.
    A reset_time that is not an ISO timestamp is left out (the window has no reset shown), never guessed."""
    try:
        q = j["usages"]
        seat = {"ts": int(now)}
        for key, wid, _, period in KIMI_WINDOWS:
            e = q.get(key)
            u = _f(e.get("used_ratio")) if isinstance(e, dict) else None
            if u is None:
                continue
            seat[wid], seat[wid + "p"] = round(min(max(u, 0.0), 1.0), 4), period
            if isinstance(e.get("reset_time"), str):
                try:
                    seat[wid + "r"] = int(_fromiso(e["reset_time"]).timestamp())
                except ValueError:
                    pass
    except (AttributeError, KeyError, TypeError):
        return None
    return seat if any(wid in seat for _, wid, _, _ in KIMI_WINDOWS) else None


def kimi_email(base, headers, post):
    """The signed-in account's address from Kimi Code's own "who am I" call (its login file holds none): "" when it answers that there is none (a phone-only account), None when it could not be asked."""
    code, j = post(urllib.request.Request(base + "/me", headers=headers), 10)
    if code != 200 or not isinstance(j, dict):
        return None
    e = j.get("email")
    return e if isinstance(e, str) else ""


def fetch_kimi(now, home=None, post=http_json):
    """-> (seat, email) like fetch_muse: no seat at all (so no tab) when Kimi Code is not installed; installed but with no usable login, a note that says to log in."""
    if not kimi_installed(home):
        return None, None
    state, tok = kimi_token(now, home)
    if state == "none":
        return {"ok": False, "note": KIMI_SIGNED_OUT}, None
    if state == "expired":
        return {"ok": False, "note": KIMI_EXPIRED}, None
    base = kimi_base(home)
    if base is None:
        return {"ok": False, "note": "Kimi usage not read: KIMI_CODE_BASE_URL is not an https address"}, None
    headers = {"Authorization": "Bearer " + tok, "Accept": "application/json"}
    code, j = post(urllib.request.Request(base + "/usages", headers=headers), 10)
    if code in (401, 403):
        return {"ok": False, "note": KIMI_EXPIRED}, None
    email = kimi_email(base, headers, post) if code == 200 else None      # offline: no second 10 s wait
    seat = kimi_seat(j, now) if code == 200 else None
    if not seat:
        return {"ok": False, "note": "Kimi usage unavailable (%s)" % (_bad(code, j) if code != 200 else "unexpected response")}, email
    return seat, email


LS_PATH = "/exa.language_server_pb.LanguageServerService/GetUserStatus"
LS_BODY = json.dumps({"metadata": {"ideName": "antigravity", "extensionName": "antigravity", "locale": "en"}}).encode()
LS_PS = ("$ErrorActionPreference='SilentlyContinue';"       # the IDE's language server, or the CLI (agy.exe), which embeds one
         "$r=@(foreach($p in @(Get-CimInstance Win32_Process -Filter \"Name='language_server_windows_x64.exe' OR Name='agy.exe'\")){"
         "[pscustomobject]@{ProcessId=$p.ProcessId;CommandLine=$p.CommandLine;"
         "Ports=@(Get-NetTCPConnection -OwningProcess $p.ProcessId -State Listen | ForEach-Object{$_.LocalPort})}});"
         "ConvertTo-Json -InputObject $r -Compress -Depth 3")


LS_ADMIN = "Antigravity is running as administrator, so its quota can't be read. Start it from a normal (non-admin) window."
LS_AGY = "Open the Antigravity app to read Gemini quota (the agy CLI doesn't share it)"     # agy.exe hosts a server but its csrf token is not on its command line
LS_OFF = "Antigravity isn't running — open the Antigravity app to update"


def parse_ls_procs(text):
    """The probe's JSON -> [(csrf token, [listening ports])]; a process with a token but no port is dropped.
    A process whose command line is empty (Windows hides it from a normal process when the target runs as administrator)
    comes back as (None, []), once; one whose command line is readable but carries no token (agy.exe) as ("", []), once. Tokens are never logged."""
    try:
        j = json.loads(text)
    except (TypeError, ValueError):
        return []
    out, hidden, bare = [], False, False
    for p in [j] if isinstance(j, dict) else j if isinstance(j, list) else []:
        if not isinstance(p, dict):
            continue
        cmd = str(p.get("CommandLine") or "").strip()
        hidden = hidden or not cmd
        m = re.search(r"--csrf_token[=\s]+(\S+)", cmd)
        ports = p.get("Ports")
        ports = [x for x in (ports if isinstance(ports, list) else [ports]) if isinstance(x, int)]
        bare = bare or bool(cmd) and not m
        if m and ports:
            out.append((m.group(1).strip("\"'"), ports))
    return out + [(None, [])] * hidden + [("", [])] * bare


def ls_probe():
    """The one PowerShell call: Antigravity's language-server processes with their csrf token and listening ports."""
    if os.name != "nt":
        return []
    import base64
    try:
        r = run_bounded(["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", base64.b64encode(LS_PS.encode("utf-16-le")).decode()],
                        30, stdin=subprocess.DEVNULL, creationflags=CHILD_FLAGS)
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_ls_procs(r.stdout.decode("utf-8", "replace"))


def query_ls(port, csrf):
    """GetUserStatus on 127.0.0.1:<port>, https (self-signed, so unverified: loopback only) then http; the parsed 200 body or None."""
    import ssl
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect, urllib.request.HTTPSHandler(context=ctx))
    for scheme in ("https", "http"):
        req = urllib.request.Request("%s://127.0.0.1:%d%s" % (scheme, int(port), LS_PATH), data=LS_BODY, method="POST",
                                     headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1",
                                              "X-Codeium-Csrf-Token": csrf})
        try:
            with opener.open(req, timeout=5) as r:
                if r.status == 200:
                    return json.loads(r.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
            pass
    return None


def gemini_pool_id(fams):
    """A stable, neutral window id for one quota group (its models, in order): no model name reaches the page."""
    return "pool-%08x" % zlib.crc32("|".join(fams).encode("utf-8"))


def parse_gemini(j, now):
    """GetUserStatus -> seat dict with one window per (remainingFraction, resetTime) group, or None when the shape is not the expected one.
    seat["n"] maps window id -> label. Antigravity gives a group no name of its own, so a group of several models is "Pool 1", "Pool 2"...
    in the order it lists them, and only a group of exactly one model (a limit of that model alone) is named after it (owner, r11)."""
    try:
        cfgs = j["userStatus"]["cascadeModelConfigData"]["clientModelConfigs"]
        groups = {}
        for c in cfgs:
            q = c.get("quotaInfo") if isinstance(c, dict) else None
            if not isinstance(q, dict) or not q.get("resetTime"):
                continue                # no quota on this model
            frac = _f(q.get("remainingFraction") or 0)                  # proto3 JSON leaves a zero out, and writes NaN as "NaN"
            if frac is None:
                continue
            frac = round(frac, 4)
            reset = int(_fromiso(q["resetTime"]).timestamp())
            fam = re.sub(r"\s*\((?:Low|Medium|High|XHigh)\)\s*$", "", str(c["label"])).strip()
            fams = groups.setdefault((frac, reset), [])
            if fam not in fams:
                fams.append(fam)
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    if not groups:
        return None
    seat, pools = {"ts": int(now), "n": {}}, {}
    for (frac, reset), fams in groups.items():
        wid = gemini_pool_id(fams)
        if wid in seat["n"] and seat[wid] >= 1 - frac:
            continue                    # two groups of the same models: keep the more used
        label = fams[0] if len(fams) == 1 else pools.setdefault(wid, "Pool %d" % (len(pools) + 1))
        seat["n"][wid], seat[wid], seat[wid + "r"], seat[wid + "p"] = label, round(1 - frac, 4), reset, 18000
    try:
        plan = j["userStatus"]["planStatus"]["planInfo"]["planName"]
        if isinstance(plan, str) and plan:
            seat["plan"] = plan
    except (KeyError, TypeError):
        pass
    try:
        email = j["userStatus"].get("email")        # the account the quota belongs to: the same answer, so never another application's idea of who is signed in
        if isinstance(email, str) and email:
            seat["email"] = email                   # sample() takes it out again: it is the provider cache's, never the history's
    except (KeyError, TypeError, AttributeError):
        pass
    return seat


def read_gemini(now, probe=ls_probe, query=query_ls):
    """(seat, note): the seat from the running Antigravity language server, else None with why - LS_ADMIN when a process exists
    whose command line cannot be read, LS_AGY when only a tokenless agy.exe is there, LS_OFF when none is running or no port answers."""
    hidden = bare = False
    for csrf, ports in probe():
        hidden, bare = hidden or csrf is None, bare or csrf == ""
        for port in ports if csrf else []:
            seat = parse_gemini(query(port, csrf), now)
            if seat:
                return seat, ""
    return None, LS_ADMIN if hidden else LS_AGY if bare else LS_OFF


GEMINI_CRED = "gemini:antigravity"          # Antigravity's login in the Windows Credential Manager (a generic credential)
GEMINI_API = "https://daily-cloudcode-pa.googleapis.com/v1internal"     # not cloudcode-pa: that host answered stale 100 % values
GEMINI_VER = "2.34.0"                       # shortcut: used when the installed app's version cannot be read; nothing else depends on it, bump it with the app
GEMINI_NO_LOGIN = "Sign in to Antigravity once"
GROK_SIGNED_OUT = "not signed in to Grok: run grok to sign in"
MUSE_SIGNED_OUT = "Muse isn't signed in — open Settings → Muse to sign in."     # muse_usage_for_dashboard.py's error, which muse_seat keeps as the note
SIGNED_OUT_NOTES = (KIMI_SIGNED_OUT, GEMINI_NO_LOGIN, GROK_SIGNED_OUT, MUSE_SIGNED_OUT)     # the notes that mean "no account here", not "could not read it"
GEMINI_EXPIRED = "Antigravity sign-in expired — open Antigravity"
GEMINI_PERIOD = {"weekly": WEEK, "5h": 18000}       # the quota summary's bucket windows -> seconds
GEMINI_WLABEL = {"weekly": "Weekly", "5h": "5-hour"}
GEMINI_TOKEN = {}                           # a refreshed access token, in memory only: the credential is never written back
GEMINI_PAIRS = []                           # the OAuth client id/secret pairs found in the installed app (see gemini_pairs for when it is scanned)
GEMINI_SCAN = {"scanned": False, "sig": None, "lock": threading.Lock()}     # "scanned"/"sig": the installed app was scanned, and language_server.exe then had this (mtime, size): it is scanned again only once that changes, whether the scan found pairs or none
GEMINI_PROJECT = {}                         # email -> Cloud Code companion project


def cred_read(target):
    """The bytes of one Windows Credential Manager generic credential, or None (not there, not Windows). Never logged."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    class CRED(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
                    ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                    ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
                    ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR)]
    adv = ctypes.WinDLL("advapi32")
    adv.CredReadW.argtypes, adv.CredReadW.restype = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(CRED))), wintypes.BOOL
    adv.CredFree.argtypes = (ctypes.c_void_p,)
    p = ctypes.POINTER(CRED)()
    if not adv.CredReadW(target, 1, 0, ctypes.byref(p)):
        return None
    try:
        return ctypes.string_at(p.contents.CredentialBlob, p.contents.CredentialBlobSize)
    finally:
        adv.CredFree(p)


def gemini_login(blob):
    """The credential's JSON -> {"access", "refresh", "exp" (epoch s), "email"}, or None when it is not the expected shape."""
    try:
        j = json.loads(blob.decode("utf-8-sig"))
        t = j["token"]
        access, refresh = t["access_token"], t.get("refresh_token")
        if not isinstance(access, str) or not access:
            return None
        exp = int(_fromiso(t["expiry"]).timestamp()) if t.get("expiry") else 0
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    email = j.get("id_token_email")
    return {"access": access, "refresh": refresh if isinstance(refresh, str) and refresh else None, "exp": exp, "email": email if isinstance(email, str) and email else None}


def gemini_version(path=None):
    """The installed Antigravity app's version (its exe's file version), else GEMINI_VER."""
    exe = path or os.path.join(os.environ.get("LOCALAPPDATA") or "", "Programs", "Antigravity", "Antigravity.exe")
    if os.name != "nt" or not os.path.isfile(exe):
        return GEMINI_VER
    try:
        import ctypes
        from ctypes import wintypes
        v = ctypes.WinDLL("version")
        v.GetFileVersionInfoSizeW.argtypes, v.GetFileVersionInfoSizeW.restype = (wintypes.LPCWSTR, ctypes.c_void_p), wintypes.DWORD
        v.GetFileVersionInfoW.argtypes, v.GetFileVersionInfoW.restype = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p), wintypes.BOOL
        v.VerQueryValueW.argtypes, v.VerQueryValueW.restype = (ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT)), wintypes.BOOL
        n = v.GetFileVersionInfoSizeW(exe, None)
        buf = ctypes.create_string_buffer(n)
        pv, ln = ctypes.c_void_p(), wintypes.UINT()
        if not n or not v.GetFileVersionInfoW(exe, 0, n, buf) or not v.VerQueryValueW(buf, "\\", ctypes.byref(pv), ctypes.byref(ln)):
            return GEMINI_VER
        ms, ls = struct.unpack("<II", ctypes.string_at(pv.value + 8, 8))       # VS_FIXEDFILEINFO.dwFileVersionMS / LS
        return "%d.%d.%d" % (ms >> 16, ms & 0xFFFF, ls >> 16) if ms >> 16 else GEMINI_VER
    except (OSError, ValueError, struct.error):
        return GEMINI_VER


def gemini_exe():
    return os.path.join(os.environ.get("LOCALAPPDATA") or "", "Programs", "Antigravity", "resources", "bin", "language_server.exe")


def gemini_exe_sig(path=None):
    """(mtime, size) of the installed language server, None when it cannot be read: what tells an app update from the same file."""
    try:
        st = os.stat(path or gemini_exe())
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def gemini_oauth_pairs(path=None):
    """[(client id, client secret)] found inside the installed language server (every id with every secret), or [].
    Read at run time on purpose: no client secret is kept in this repo. The file is ~200 MB, so gemini_pairs runs this once (and again only when the file has changed), and only when a token has to be refreshed."""
    exe = path or gemini_exe()
    idr, sr = re.compile(rb"\d{6,}-[a-z0-9]{20,}\.apps\.googleusercontent\.com"), re.compile(rb"GOCSPX-[A-Za-z0-9_-]{28}")
    ids, secs, tail = [], [], b""
    try:
        with open(exe, "rb") as fh:
            while True:
                chunk = fh.read(8 << 20)
                if not chunk:
                    break
                data = tail + chunk
                ids += [m.group().decode() for m in idr.finditer(data)]
                secs += [m.group().decode() for m in sr.finditer(data)]
                tail = data[-200:]              # a match cut by the chunk edge is whole in the next scan (and found twice: de-duplicated below)
    except OSError:
        return []
    return [(i, s) for i in dict.fromkeys(ids) for s in dict.fromkeys(secs)]


def gemini_pairs(scan=gemini_oauth_pairs, stat=gemini_exe_sig):
    """GEMINI_PAIRS, scanning the installed app for them: once, and again only when language_server.exe's (mtime, size) differs from what it was for the last scan (an app update can
    change the client pairs, and a scan that hit a file busy during an update finds none), never while it is unchanged; never by two threads at once. A rescan that finds some replaces the
    pairs; one that finds none keeps the ones already known."""
    with GEMINI_SCAN["lock"]:
        sig = stat()                    # taken before the scan, so an update that lands during it is seen as a change next time
        if not GEMINI_SCAN["scanned"] or sig != GEMINI_SCAN["sig"]:
            found = scan()
            if found:
                GEMINI_PAIRS[:] = found
            GEMINI_SCAN.update(scanned=True, sig=sig)
    return GEMINI_PAIRS


def gemini_refresh(refresh_token, post=http_json, pairs=None):
    """A new access token for the saved refresh token -> (token, exp) | ("expired", 0) when Google refuses it | (None, 0) when it could not be asked.
    Tries each client pair found in the installed app until one is accepted; the working pair goes first the next time."""
    if pairs is None:
        pairs = gemini_pairs()
    refused = False
    for i, (cid, sec) in enumerate(list(pairs)):
        body = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": cid, "client_secret": sec}).encode()
        code, j = post(urllib.request.Request("https://oauth2.googleapis.com/token", data=body, method="POST",
                                              headers={"Content-Type": "application/x-www-form-urlencoded"}), 15)
        if code == 200 and isinstance(j, dict) and isinstance(j.get("access_token"), str):
            if i:
                pairs.insert(0, pairs.pop(i))
            return j["access_token"], int(time.time()) + int(_f(j.get("expires_in")) or 3000)
        if code == 0:
            return None, 0
        refused = refused or code in (400, 401)     # invalid_grant (a revoked login) and invalid_client (the wrong pair) look alike: expired only once every pair refused
    return ("expired", 0) if refused else (None, 0)


def parse_gemini_quota(j, now):
    """retrieveUserQuotaSummary -> seat dict with one window per (group, bucket), or None when the shape is not the expected one.
    The window id is a stable hash of the group's name and the bucket's window; the label is "<group> · Weekly" or "<group> · 5-hour". A bucket with no
    remainingFraction is 0 left (the API leaves a zero out). A bucket whose window is neither weekly nor 5h is skipped, never guessed at."""
    try:
        seat = {"ts": int(now), "n": {}}
        for g in j["groups"]:
            name = str(g["displayName"]).strip()
            for b in g.get("buckets") or []:
                period = GEMINI_PERIOD.get(b.get("window"))
                frac = _f(b.get("remainingFraction") or 0)
                if period is None or frac is None or not name:
                    continue
                wid = gemini_pool_id([name, b["window"]])
                seat["n"][wid] = "%s · %s" % (name, GEMINI_WLABEL[b["window"]])
                seat[wid], seat[wid + "p"] = round(1 - min(max(frac, 0.0), 1.0), 4), period
                if b.get("resetTime"):
                    seat[wid + "r"] = int(_fromiso(b["resetTime"]).timestamp())
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return seat if seat["n"] else None


def read_gemini_api(now, cred=cred_read, post=http_json, version=None, refresh=gemini_refresh):
    """(seat, note) from Antigravity's own login and Google's Cloud Code quota API, no running app needed; (None, None) when there is no credential at all
    (the caller then tries the running language server). The access token lasts an hour: an expired one is refreshed IN MEMORY (GEMINI_TOKEN), the
    credential is never written back. No token and no address is logged."""
    login = gemini_login(cred(GEMINI_CRED) or b"")
    if not login:
        return None, None
    tok, exp = login["access"], login["exp"]
    if GEMINI_TOKEN.get("for") == login["refresh"] and GEMINI_TOKEN.get("exp", 0) > exp:
        tok, exp = GEMINI_TOKEN["access"], GEMINI_TOKEN["exp"]
    ua = "antigravity/hub/%s windows/amd64" % (version or gemini_version())      # the user agent decides which quota groups come back: this one has all three
    for attempt in (0, 1):
        if exp <= now + 60 or attempt:             # expired (or the API just refused the token): ask for a new one
            if not login["refresh"]:
                return None, GEMINI_EXPIRED
            new, nexp = refresh(login["refresh"], post)
            if new == "expired":
                return None, GEMINI_EXPIRED
            if new is None:
                return None, "Antigravity usage unavailable (could not refresh the sign-in)"
            GEMINI_TOKEN.update({"for": login["refresh"], "access": new, "exp": nexp})
            tok, exp = new, nexp
        hdr = {"Authorization": "Bearer " + tok, "Content-Type": "application/json", "User-Agent": ua}
        proj = GEMINI_PROJECT.get(login["email"] or "")
        if not proj:
            code, j = post(urllib.request.Request(GEMINI_API + ":loadCodeAssist", data=b'{"metadata":{"ideType":"ANTIGRAVITY"}}', method="POST", headers=hdr), 15)
            p = j.get("cloudaicompanionProject") if isinstance(j, dict) else None
            proj = p if isinstance(p, str) and p else p.get("id") if isinstance(p, dict) else None
            if code in (401, 403) and not attempt:
                continue
            if code != 200 or not proj:
                return None, "Antigravity usage unavailable (%s)" % (_bad(code, j) if code != 200 else "no Cloud Code project on this account")
            GEMINI_PROJECT[login["email"] or ""] = proj
        code, j = post(urllib.request.Request(GEMINI_API + ":retrieveUserQuotaSummary", data=json.dumps({"project": proj}).encode(), method="POST", headers=hdr), 15)
        if code in (401, 403) and not attempt:
            GEMINI_PROJECT.pop(login["email"] or "", None)      # the remembered project may be what it refused: look it up again with the new token
            continue
        if code != 200:
            return None, "Antigravity usage unavailable (%s)" % _bad(code, j)
        seat = parse_gemini_quota(j, now)
        if not seat:
            return None, "Antigravity usage unavailable (unexpected response)"
        if login["email"]:
            seat["email"] = login["email"]      # sample() takes it out again: it is the provider cache's, never the history's
        return seat, ""
    return None, GEMINI_EXPIRED


def read_gemini_any(now, api=None, ls=None):
    """The Gemini seat: Antigravity's own login first; only a PC with no such credential falls back to the running language server (the older IDE)."""
    seat, why = (api or read_gemini_api)(now)
    if seat or why is not None:
        return seat, why
    seat, why = (ls or read_gemini)(now)
    return (seat, "") if seat else (None, GEMINI_NO_LOGIN if why == LS_OFF else why)       # "not running" says nothing useful once we know there is no login; an admin or agy note still does


class PcacheError(Exception):
    """The provider cache exists but cannot be read as a JSON object: a read-modify-write must not carry on from an empty one and replace it."""


def _keep_bad_pcache():
    """One copy of an unparseable PCACHE for diagnosis, named by the file's own mtime (<name>.bad-<mtime>): the same bad file is copied once, not at every attempt.
    -> the copy's path, or None when it could not be kept."""
    try:
        dst = "%s.bad-%d" % (PCACHE, int(os.stat(PCACHE).st_mtime))
        if not os.path.exists(dst):
            shutil.copy2(PCACHE, dst)
        return dst
    except OSError:
        return None


def load_pcache(strict=False):
    """The provider cache. A missing file is {}. One that exists but cannot be read or parsed is {} for a plain read (the page just shows less), but with `strict`
    (every read-modify-write: pcache_txn, pcache_merge) it raises PcacheError, after keeping a copy of an unparseable one, so the save that follows cannot
    replace the whole cache with an empty one. An empty (0-byte) file is {} either way: it cannot hold a pending reset claim."""
    try:
        with open(PCACHE, encoding="utf-8-sig") as fh:
            text = fh.read()
        if not text.strip():
            return {}
        c = json.loads(text)
        if not isinstance(c, dict):
            raise ValueError("not a JSON object")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        if not strict:
            return {}
        kept = _keep_bad_pcache() if isinstance(e, ValueError) else None
        raise PcacheError("%s cannot be read (%s) and was left as it is.%s Check the seats' limits first, then repair or delete the file; "
                          "deleting it forgets pending resets." % (PCACHE, type(e).__name__, " A copy of it is %s." % kept if kept else "")) from e
    c.pop("cursor", None)                                   # Cursor folded into Grok
    (c.get("emails") or {}).pop("cursor", None)
    return c


def save_pcache(c):
    """Replace PCACHE atomically. Callers outside the selftest go through pcache_txn() or pcache_merge(), which hold pcache_lock()."""
    tmp = PCACHE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(c, fh, separators=(",", ":"))
        fh.flush()
        os.fsync(fh.fileno())                                   # on disk before it replaces the old file: a crash must not leave an empty cache in its place
    os.replace(tmp, PCACHE)


@contextlib.contextmanager
def pcache_txn(wait=None):
    """A read-modify-write of the provider cache (the app, a one-shot sample and --backfill all write it): under pcache_lock() (`wait` s at most, LOCK_WAIT when None), the
    file as it is now, then saved. Keep the body short and off the network; a long read uses pcache_merge() instead. A cache that exists but cannot be
    parsed raises PcacheError here (nothing is saved): see load_pcache."""
    with pcache_lock(LOCK_WAIT if wait is None else wait):
        c = load_pcache(strict=True)
        yield c
        save_pcache(c)


_GONE = object()


def _merge(fresh, before, after):
    """Apply to `fresh` only what changed from `before` to `after`: dicts recurse, anything else is replaced or removed."""
    for k in set(before) | set(after):
        b, a = before.get(k, _GONE), after.get(k, _GONE)
        if a is b or a == b:
            continue
        if a is _GONE:
            fresh.pop(k, None)
        elif isinstance(a, dict) and isinstance(b, dict) and isinstance(fresh.get(k), dict):
            _merge(fresh[k], b, a)
        else:
            fresh[k] = a


def pcache_merge(before, after, *, refreshed=None):
    """Merge a slow reader's changes into the current cache without touching unrelated entries (a pending reset claim, for example).
    A forced refresh owns its provider as a unit, not just the fields that differed from the snapshot it started with."""
    with pcache_txn() as c:
        if refreshed is not None:
            current = provider_view(c, refreshed)
            before, after = provider_view(before, refreshed), provider_view(after, refreshed)
            if current != before:
                # A sample landed first: keep a later reading or a removal. Otherwise apply the complete forced result, not a
                # blend of the two (an idle flag or old address from the sample must not survive a refresh that did not set it).
                key = "gemini_read" if refreshed == "gemini" else refreshed
                if before == after or key not in current or key not in after or current[key]["at"] > after[key]["at"]:
                    return
                before = current
        _merge(c, before, after)


def read_live(pid, label, fetch, every, now, force, cache, login=None):
    """A rate-limited live provider: reuse the last result inside `every` seconds unless forced.
    An unknown address drops the displayed email unless the read could not ask (None) and the seat's login file is unchanged.
    Keep the last known address privately in the provider cache for comparison across gaps. A change stamps the seat
    with the time as "lg" so it cannot show a previous account's reading (see of_login)."""
    c = cache.get(pid) or {}
    if not force and c.get("at") and now - c["at"] < every:
        return c.get("seat")
    stamp = login() if login else None      # taken before fetch reads the file: a rewrite in between drops the address next time
    seat, email = fetch(now)
    was = c.get("lastEmail") or ((cache.get("emails") or {}).get(pid) or {}).get(label)
    lg = int(now) if email and was and was.lower() != email.lower() else c.get("lg")
    if seat and lg:
        seat = dict(seat, lg=lg)
    cache[pid] = {"at": int(now), "seat": seat, **({"login": stamp} if stamp else {}), **({"lg": lg} if lg else {})}
    if email or was:
        cache[pid]["lastEmail"] = email or was
    if email:
        cache.setdefault("emails", {}).setdefault(pid, {})[label] = email
    elif email == "" or not (seat and stamp and stamp == c.get("login") == login()):      # none, signed out or maybe another login: unknown, never the previous account's
        ((cache.get("emails") or {}).get(pid) or {}).pop(label, None)
    return seat


# ---------------------------------------------------------------- Claude reset credits (read-only)

CREDITS_EVERY = 6 * 3600     # one read per seat per 6 h, whatever the outcome; 429 and 401/403 also hold the seat for that long
CREDITS_URL = "https://api.anthropic.com/api/oauth/usage?cedar_ember=1&skip_spend=1"
CLI_FALLBACK = "2.1.322"     # claude-cli-account.ps1 Probe-Usage uses the same fallback when `claude` is not runnable
CREDIT_KINDS = {"session": "5-hour reset", "weekly": "Weekly reset", "fable": "Fable reset", "full": "Full reset", "other": "Reset"}
GRANT_ID = re.compile(r"[a-z0-9_-]{1,40}")
COMPLETE_TS = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})")
_ver = [0, ""]               # when `claude --version` was last read, and what it said


def credits_enabled(cfg=None):
    """`claudeResetCredits` in rotator.local.json (next to this script): false turns every Claude reset-credit call and the page column off. Default on."""
    try:
        with open(cfg or os.path.join(HERE, "rotator.local.json"), encoding="utf-8-sig") as fh:
            return json.load(fh).get("claudeResetCredits") is not False
    except (OSError, ValueError, AttributeError):
        return True


def autoupdate_enabled(cfg=None):
    """`autoUpdate` in rotator.local.json (next to this script): false stops the dashboard installing updates by itself (it then offers an Update now button). Default on."""
    try:
        with open(cfg or os.path.join(HERE, "rotator.local.json"), encoding="utf-8-sig") as fh:
            return json.load(fh).get("autoUpdate") is not False
    except (OSError, ValueError, AttributeError):
        return True


UPDATE_RETRY = 6 * 3600     # an update that failed is not tried again by itself for the same set of files before this
UPDATE = {"state": "idle", "text": "", "attempt": 0, "restart": False}     # in memory: "running" while an update installs, "failed" (with why) after one that did not, "restart_failed" (the whole sentence) after one that installed but whose restart could not happen; the last good one is in the provider cache ("updated"). `attempt`: when the latest update started (epoch ms), so a page can tell its own attempt's outcome from an older one's; `restart`: a restart has been handed off and has not failed (yet)


def drift_blobs(drift):
    """The git blob ids of the server files at the commit a drift state was compared with (its `serverBlobs`, rotator-sync's server_blobs; the update_hold record, update_hold_of, carries the same key) -> {name: id or None}, None when it has none (an older rotator-sync wrote it) or when it has no id at all (a git failure: a real commit holds the server files, so all-None means unknown, and the commit compare decides)."""
    b = (drift or {}).get("serverBlobs")
    got = {str(k): (str(v) if v else None) for k, v in b.items()} if isinstance(b, dict) and b else None
    return got if got and any(got.values()) else None


def update_hold_of(cache):
    """The hold in a provider cache (`update_hold`: {at, sig, sha, serverBlobs, code}, written when an update installed server code that crashed at start), or None. An update_try an older build wrote with
    restartFailed in it is read as the hold it was (migrate_hold moves it, under the lock)."""
    cache = cache if isinstance(cache, dict) else {}
    h = cache.get("update_hold")
    if isinstance(h, dict):
        return h
    t = cache.get("update_try")
    if isinstance(t, dict) and t.get("restartFailed") and not t.get("ok"):
        return {k: t[k] for k in ("at", "sig", "sha", "serverBlobs") if k in t}
    return None


def migrate_hold(c):
    """Inside pcache_txn: move a hold an older build kept in update_try (restartFailed) into update_hold, and leave update_try as the plain last attempt. That record has no `code`: when the server files it replaced
    (its `files`) are exactly the ones whose content on disk is not what this server loaded, the code on disk is the held code, and its id (the formula of server_build_id) is set, so a server running it clears the hold;
    otherwise it is left without one (clear_update_hold never clears it; an update that installs different server files does). -> the hold, or None."""
    h = update_hold_of(c)
    if h is not None and not isinstance(c.get("update_hold"), dict):
        t = c.get("update_try")
        legacy = [str(x) for x in (t.get("files") if isinstance(t, dict) else None) or [] if isinstance(x, str)]
        if legacy and sorted(legacy) == sorted(changed_server_files()):
            h["code"] = hashlib.sha1(read_server_sig()).hexdigest()[:10]
        c["update_hold"] = h
        if isinstance(t, dict) and t.get("restartFailed"):
            c["update_try"] = {"at": t.get("at"), "ok": False, "sig": t.get("sig")}
    return h


def clear_update_hold(wait=3):
    """Called once the server is up (serve), and again by every auto_update (so a clear that could not take the lock then is retried): the hold (update_hold) goes when its `code` is the code this process runs (server_build_id),
    i.e. a restart into the held code worked after all. Not on a crash (the process never gets here), not on a restart that was only slow (the old server is still the one running). Waits at most `wait` s for the cache lock."""
    try:
        if str((load_pcache().get("update_hold") or {}).get("code")) == server_build_id():      # a cheap look first: the lock and a rewrite only when it is going to change
            with pcache_txn(wait) as c:
                if str((c.get("update_hold") or {}).get("code")) == server_build_id():
                    c.pop("update_hold", None)
                    return True
    except (PcacheError, OSError, TimeoutError, AttributeError) as e:
        applog("could not clear the update hold: %s" % e)
    return False


def hold_applies(hold, names, ref="", blobs=None):
    """True when `hold` (the stored update_hold: an update that installed but whose new server code would not start) is what GitHub has now: the same server files when both sides know their git blob
    ids (`blobs`: drift_blobs of the drift state; a later commit that leaves them alone is the same code, one that changes one is new code), else the same commit (`ref`) when both are known, else the same files that differed."""
    if not isinstance(hold, dict):
        return False
    held = drift_blobs(hold)
    if held and blobs:
        return held == blobs
    if hold.get("sha") and ref:
        return hold.get("sha") == ref
    return hold.get("sig") == "|".join(sorted(names))


def hold_superseded(hold, ref="", blobs=None):
    """True when what is installed now (`ref`, `blobs`: the commit and server blob ids an update just installed) is known to differ from the held code: the hold has nothing left to hold back. Unknown is not different."""
    held = drift_blobs(hold)
    if held and blobs:
        return held != blobs
    if isinstance(hold, dict) and hold.get("sha") and ref:
        return hold.get("sha") != ref
    return False


def update_decision(names, auto, busy, tried, now, ref="", blobs=None, hold=None):
    """What the dashboard does about the files that differ from GitHub (`names`; `ref`: the commit GitHub is at now, ref_sha of the drift state; `blobs`: drift_blobs of it; `tried`: the provider cache's update_try, the last attempt;
    `hold`: its update_hold, update_hold_of): "none" (nothing differs), "manual" (autoUpdate is off: the page offers Update now),
    "wait" (a refresh, switch or reset is running: not while anything else is), "hold" (an update installed but its new server code would not start: never again by itself while GitHub's server files are those, see hold_applies),
    "backoff" (the same files failed to install less than UPDATE_RETRY ago) or "apply"."""
    if not names:
        return "none"
    if not auto:
        return "manual"
    if busy:
        return "wait"
    if hold_applies(hold, names, ref, blobs):
        return "hold"
    if isinstance(tried, dict) and not tried.get("ok") and not tried.get("restartFailed"):
        if tried.get("sig") == "|".join(sorted(names)) and now - (_f(tried.get("at")) or 0) < UPDATE_RETRY:
            return "backoff"
    return "apply"


def ref_sha(drift):
    """The commit a drift state (rotator-sync's .rotator-drift.json) was compared with: its `ref` ("origin/main <sha>") cut to the short sha, "" when there is none."""
    return (str((drift or {}).get("ref") or "")).split(" ")[-1][:12]


def held_state(drift, cache):
    """The hold the page tells the owner about, {"at": when the new code failed to start (epoch s, None when not known)},
    or None: the drift state (`drift`) shows files differing from GitHub and the provider cache's update_hold (`cache`) is a held-back update (hold_applies) of what GitHub has now."""
    drift, tried = drift if isinstance(drift, dict) else {}, update_hold_of(cache)
    if not drift.get("differing") or not hold_applies(tried, [str(x) for x in drift.get("differing") or []], ref_sha(drift), drift_blobs(drift)):
        return None
    return {"at": int(_f(tried.get("at")) or 0) or None}


def in_checkout(here=None):
    """This script sits in a git checkout (its own folder or the one above holds a .git: a clone, or a worktree of one) -> True. Such a copy is updated with git, never with
    rotator-sync: rotator-sync only refuses its own clone, so a developer's other worktree would have its working files replaced with GitHub's."""
    here = here or HERE
    return any(os.path.exists(os.path.join(d, ".git")) for d in (here, os.path.dirname(os.path.abspath(here))))


UPDATE_CHECKOUT = "This copy of the dashboard is a git checkout: update it with git pull there."


def update_outcome(rc, out):
    """rotator-sync --pull's exit code and output -> (ok, text for the page, a server file (usage-history.py or dashboard_settings.py) was replaced, so the server has to restart). Its output lists
    "replaced <file>" / "added <file>" per file; its last line is its error when it failed."""
    lines = [x.strip() for x in (out or "").splitlines() if x.strip()]
    # rotator-sync lists installed files only after the journal has committed.
    done = [x.split(None, 1)[1] for x in lines if x.startswith(("replaced ", "added   ", "added "))]
    restart = any(f in done for f in SERVER_FILES)
    if rc:
        why = lines[-1] if lines else "it gave no reason"
        bad = [x for x in lines if "could not be put back" in x or "restore by hand" in x]
        if bad:      # the rollback itself failed for some files: "Nothing was changed" would be the opposite of the truth, and the list of files is what the owner needs
            lst = re.search(r"(?:copies|restore by hand): (.*)$", bad[-1])
            stamp = None if lst and ".bak-sync-" in lst.group(1) else re.search(r"\.bak-sync-[\w-]+", bad[-1])      # which backups to restore from: the backups are the only copy of the old files. A recovered pull's list names each file's own backup already; a failed pull's list does not, so its stamp is added here
            return False, "The update failed and some files could not be put back%s: %s" % ("; restore them from their %s copies" % stamp.group(0) if stamp else "", scrub_update(lst.group(1) if lst else bad[-1])[:900]), False
        if done:
            return False, "The files were installed, but the update did not finish (%s). Check the update log." % scrub_update(why)[:200], restart
        return False, "The update did not install (%s). Nothing was changed." % scrub_update(why)[:200], False
    text = "Updated %d file%s." % (len(done), "" if len(done) == 1 else "s") if done else "Already up to date."
    text += "".join(" " + x for x in update_notes(out))      # rotator-sync's follow-up instructions (restart the proxy, re-run the installer, restore by hand after a recovered pull), also when no file was replaced: the plain status lines are the page's own business
    return True, text, restart


def server_backup_for_running(name):
    """The `<name>.bak-sync-*` copy in the live folder (HERE) whose bytes are what this process loaded of the server file `name` (SERVER_SIGS), the newest such, as a file name; None when there is none. rotator-sync keeps the
    copy of every file an update replaces and never prunes them, so the running code's own copy is there unless the owner removed it. The candidates are read whole (the files are small), after a cheap size check."""
    want = SERVER_SIGS.get(name)
    if not want:
        return None
    try:
        names = sorted((x for x in os.listdir(HERE) if x.startswith(name + ".bak-sync-")), reverse=True)      # the stamp is YYYYMMDD-HHMMSS: the name sorts by time
    except OSError:
        return None
    for n in names:
        try:
            p = os.path.join(HERE, n)
            if os.path.getsize(p) == len(want):
                with open(p, "rb") as fh:
                    if fh.read() == want:
                        return n
        except OSError:
            continue
    return None


def restart_failed_text(why, changed=None):
    """The page's sentence when an update installed but the new server code crashed at start (RESTART_EXITED): why, that the old server carries on and automatic updates skip this version, that the next sign-in would start the
    crashing code, and how to go back. The way back is per server file whose content on disk is not what this server loaded (`changed`, changed_server_files() when None): the backup that holds
    the RUNNING code (server_backup_for_running), not the newest one, which after a second crashing update is a copy of the first crashing code. A file with no such backup is told to be restored from the copy that was
    this dashboard is running (the rotator clone's git history; the commit is not recorded, so the text says so). When no server file differs from what is running, the text says nothing needs restoring and drops the sign-in warning. The page files the same pull
    may have replaced are not known here (the pull's output is not kept), so the text always says to restore each from its newest backup (the one before it after two failed updates)."""
    changed = changed_server_files() if changed is None else changed
    got, lost = [], []
    for f in changed:
        b = server_backup_for_running(f)
        (got.append("%s from %s" % (f, b)) if b else lost.append(f))
    steps = []
    if got:
        steps.append("restore " + " and ".join(got))
    for f in lost:
        steps.append("no saved copy matches the running %s; restore the copy of %s this dashboard is running (for example from your rotator clone: git show <the commit you were running>:windows/%s)" % (f, f, f))
    back = "To go back, %s." % "; ".join(steps) if steps else "Nothing needs restoring: the server files on disk already match the running code."
    sign = " Until you go back, the dashboard will not start at your next sign-in." if steps else ""      # nothing differs: the next sign-in starts the code that is running now
    return ("Installed, but the new dashboard code did not start: %s. The old one is still running, and automatic updates will skip this version.%s See .usage-app-log.txt. %s "
            "If the update also replaced the page files (usage-dashboard.template.html, settings.js, usage-sim.js), restore each from its newest .bak-sync copy (after two failed updates in a row, the one before it).") % (why, sign, back)


def restart_slow_text():
    """The page's sentence when an update installed but the new server was not ready in RESTART_READY_WAIT s (RESTART_NOT_READY): new code that hangs, or a slow start on a busy PC. The old server carries on; nothing is held back, since that is not known to be the code's fault."""
    return "Installed, but the new dashboard did not become ready in %d s (new code, or a slow start on a busy PC); the old one is still running. See .usage-app-log.txt; Update now tries the restart again." % RESTART_READY_WAIT


def update_notes(out):
    """rotator-sync's follow-up lines in its output that tell the owner to act (UPDATE_NOTES: restart the proxy, re-run the installer; and a recovered interrupted update that asks to
    restore files by hand), scrubbed. Every other line (the plain status lines, a failed fetch, a recovered update that put everything back, a journal warning) is not a note; the server logs those itself."""
    lines = [x.strip() for x in (out or "").splitlines() if x.strip()]
    return [scrub_update(x)[:900] for x in lines if x.startswith(UPDATE_NOTES) or (x.startswith(RECOVERED_NOTE) and "restore by hand" in x)]


def partial_output(exc):
    """What a child killed at its time limit had printed (subprocess.TimeoutExpired's stdout and stderr, bytes or text), decoded with replacement -> one string."""
    return "".join((x.decode("utf-8", "replace") if isinstance(x, bytes) else x or "") + "\n" for x in (exc.stdout, exc.stderr))


def timeout_text(exc, rec):
    """The failure text after a pull killed at its time limit. What the pull did is not known: it may have finished its swaps and been killed before it said so, so nothing here says that nothing was changed. `rec` is the output of the recovery check
    that followed (a list of texts, empty when it did not complete): its lines about the journal, files put back or files to restore by hand are the owner's, scrubbed and capped; with none, the neutral sentence says where to look."""
    lines = [x.strip() for x in "\n".join(rec).splitlines() if x.strip()]
    keep = [scrub_update(x) for x in lines if "journal" in x or "put back" in x or "restore by hand" in x]
    if keep:
        return "The update did not finish (%s). %s" % (exc, " ".join(keep)[:900])
    return "The update did not finish (%s); it is not known whether any file was replaced. See .usage-app-log.txt, or run rotator-sync --check." % exc


UPDATE_NOTES = ("rotator-sync: the rotate proxy's files changed", "rotator-sync: the dashboard installer changed")      # the start of the two lines rotator-sync --pull prints that ask the owner to do something
RECOVERED_NOTE = "rotator-sync: recovered an interrupted update"      # also asks the owner to act, but only when it says "restore by hand" (some file could not be put back)


def scrub_update(t):
    """One line of rotator-sync's output made safe to show or log: no colour codes, tokens or email addresses."""
    t = re.sub(r"sk-ant-[A-Za-z0-9_\-]+", "[redacted]", ANSI.sub("", t))
    t = re.sub(r"(?i)bearer\s+\S+", "Bearer [redacted]", t)
    parts = BACKUP_NAME.split(t)      # a backup's name (usage-history.py.bak-sync-20260102-030405) is a long run of token characters and the owner needs it as it is: the odd parts are such names, kept
    t = "".join(p if i % 2 else re.sub(r"[A-Za-z0-9_\-.+/=]{40,}", "[redacted]", p) for i, p in enumerate(parts))
    return EMAIL_RE.sub("[email]", t)


BACKUP_NAME = re.compile(r"(?<![A-Za-z0-9_\-.+=])([A-Za-z0-9_\-.]{1,60}\.bak-sync-\d{8}-\d{6})(?![A-Za-z0-9_\-])")      # rotator-sync's backup of a file an update replaced: <name>.bak-sync-<YYYYmmdd-HHMMSS>, the whole name (a longer run of token characters around it is not one)


SERVER_FILES = ("usage-history.py", "dashboard_settings.py")      # the server's own code (the second is imported once at start): a running server keeps the old code until it restarts


def build_id(here=None):
    """What the page compares to decide it is out of date: a short hash of the server code this process started with and of the page files as they are now
    (the page is read again on every request, so a replaced page changes it at once; a replaced server changes it when the new server is up)."""
    h = hashlib.sha1(SERVER_SIG)
    for name in ("usage-dashboard.template.html", "usage-sim.js", "settings.js"):
        try:
            with open(os.path.join(here or HERE, name), "rb") as fh:
                h.update(fh.read())
        except OSError:
            pass
    return h.hexdigest()[:10]


def server_stale():
    """True when the server's files on disk differ from the ones this process loaded (an update replaced them and this process has not restarted yet), or an update is installing, or its restart is on the way or
    failed: the page files may already be new while the server code is not. A page that sees a new build while this is True would run its new script against old server code."""
    if UPDATE["state"] in ("running", "restart_failed") or UPDATE["restart"]:
        return True
    try:
        return read_server_sig() != SERVER_SIG
    except Exception:
        return False


def server_build_id():
    """A short hash of the server code this process started with and nothing else: unlike build_id() it does not change when only a page file is replaced, so it changes exactly when a restarted server answers. Update now waits for it."""
    return hashlib.sha1(SERVER_SIG).hexdigest()[:10]


def read_server_sigs():
    """The bytes of each of the server's files (SERVER_FILES) now on disk, {name: bytes} (empty for a missing one)."""
    sigs = {}
    for name, path in zip(SERVER_FILES, (os.path.abspath(__file__), os.path.join(HERE, "dashboard_settings.py"))):
        try:
            with open(path, "rb") as fh:
                sigs[name] = fh.read()
        except OSError:
            sigs[name] = b""
    return sigs


def read_server_sig():
    """The bytes of the server's files as this process loaded them (dashboard_settings.py is empty when it is missing)."""
    return b"".join(read_server_sigs().values())


SERVER_SIGS = read_server_sigs()
SERVER_SIG = read_server_sig()


def changed_server_files():
    """The server files (SERVER_FILES) whose content on disk is not what this process loaded: the ones an update replaced that this server has not restarted into."""
    now = read_server_sigs()
    return [f for f in SERVER_FILES if now.get(f) != SERVER_SIGS.get(f)]


RESTART_PORT_WAIT = 40      # s (--wait-port) the new server keeps trying for the port the old one is giving up


def new_server_argv(argv=None, exe=None, wait=RESTART_PORT_WAIT, ready_file=None):
    """The command that starts this same server again: the same interpreter, the script by its full path, every argument as it was (port, state folder), plus
    --wait-port so it can take the port over from this one, and --ready-file when given (the file the new server writes once it is built, see serve())."""
    argv = list(sys.argv if argv is None else argv)
    keep, skip = [], False
    for a in argv[1:]:
        if skip:
            skip = False
        elif a in ("--wait-port", "--ready-file"):
            skip = True
        else:
            keep.append(a)
    return [exe or sys.executable, os.path.abspath(argv[0])] + keep + ["--wait-port", str(wait)] + (["--ready-file", ready_file] if ready_file else [])


def popen_detached(argv, popen=subprocess.Popen):
    """Start the replacement server: detached from this process (DETACH_FLAGS) and, on Windows, broken away from the job object the scheduled task put this process in (BREAKAWAY_FLAG),
    so that the task's job ending does not end it. When the job does not allow breakaway CreateProcess fails with an OSError (access denied): it is started again without the flag, and that is logged.
    Not verified on Windows: whether Task Scheduler ends a job's remaining processes when the task's action process exits, so whether the replacement outlives the task run is not known."""
    kw = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True, start_new_session=os.name != "nt")
    if not BREAKAWAY_FLAG:
        return popen(argv, creationflags=DETACH_FLAGS, **kw)
    try:
        return popen(argv, creationflags=DETACH_FLAGS | BREAKAWAY_FLAG, **kw)
    except OSError as e:
        kid = popen(argv, creationflags=DETACH_FLAGS, **kw)      # refused this way too: that OSError goes to restart(), which logs it (this one is not the reason)
        applog("update: the new server could not be started outside the task's job (%s); it was started without breakaway" % e)
        return kid


RESTART_EXITED = "the new server stopped before it was ready"      # restart()'s why when the replacement died (exit code appended): the new code itself failed to start
RESTART_NOT_READY = "the new server was not ready in"      # restart()'s why when the replacement did not become ready in time (" 90 s" appended): not ready in time: a hang or a slow start; not held back (see restart_job)
RESTART_READY_WAIT = 90      # s the old server gives the new one to build its Store and icons before it lets go of the port


def restart_wait_s():
    """How long a page may wait for the restarted server to answer: the build wait, then the port takeover, plus 15 s margin. /api/update tells the page (waitS), so no page copies the numbers."""
    return RESTART_READY_WAIT + RESTART_PORT_WAIT + 15


def wait_ready(poll, ready, timeout, clock=time.time, sleep=time.sleep, step=0.25):
    """Wait for a started server to be ready -> "exited" (poll() says it ended; checked first, so one that wrote its file and then died is not trusted), "ready" (ready() is true) or
    "timeout" (after `timeout` s of `clock`)."""
    end = clock() + timeout
    while True:
        if poll() is not None:
            return "exited"
        if ready():
            return "ready"
        if clock() >= end:
            return "timeout"
        sleep(step)


def write_ready(path):
    """The new server's signal to the old one: this file appears (all at once: written aside, then renamed) when its Store and icons are built, just before it binds."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(str(os.getpid()))
    os.replace(tmp, path)


def server_pid_path(port):
    """STATE/.server-pid-<port>: the running server's own record, {"pid", "started", "port"}; one file per port, so a second server on another port (a dev copy) never overwrites it or removes it.
    usage-app-install.ps1 reads it to check that the server answering is the one its task started."""
    return os.path.join(STATE, ".server-pid-%d" % port)


def write_server_pid(port, path=None, tries=3, pause=0.2):
    """Record this process as the server (all at once: written aside, then renamed; the rename is tried `tries` times, since on Windows an installer reading the file at that moment makes it fail with
    PermissionError). Best effort: the server does not depend on it, only the installer's check does."""
    path = path or server_pid_path(port)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"pid": os.getpid(), "started": time.time(), "port": port}, fh)
        for n in range(tries):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if n + 1 >= tries:
                    raise
                time.sleep(pause)
    except OSError as e:
        applog("cannot write %s: %s" % (path, e))


def clear_server_pid(port, path=None):
    """Remove the record on a clean exit, but only when it is still this process's (a replacement server has overwritten it)."""
    path = path or server_pid_path(port)
    try:
        with open(path, encoding="utf-8") as fh:
            mine = json.load(fh).get("pid") == os.getpid()
        if mine:
            os.remove(path)
    except (OSError, ValueError, AttributeError):
        pass


def read_drift():
    try:
        with open(os.path.join(STATE, ".rotator-drift.json"), encoding="utf-8-sig") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def claude_version(now, run=run_bounded, which=shutil.which, home=None):
    """The installed Claude CLI's version (the usage endpoint's user-agent must track it), from `claude --version`, kept for 6 h; CLI_FALLBACK when it will not run.
    The binary is ~/.local/bin/claude.exe (what the `claude` wrapper runs) when it exists, else whatever `claude` resolves to: the same order as Get-CliVersion in claude-cli-account.ps1."""
    if _ver[1] and now - _ver[0] < CREDITS_EVERY:
        return _ver[1]
    v = ""
    try:
        exe = os.path.join(HOME if home is None else home, ".local", "bin", "claude.exe")
        if not os.path.isfile(exe):
            exe = which("claude")
        if exe:
            r = run([exe, "--version"], stdin=subprocess.DEVNULL, text=True, timeout=20, creationflags=CHILD_FLAGS)
            m = re.match(r"\s*(\d+\.\d+\.\d+)", r.stdout or "")
            v = m.group(1) if m else ""
    except (OSError, subprocess.SubprocessError):
        pass
    _ver[0], _ver[1] = now, v or CLI_FALLBACK
    return _ver[1]


def _iso(s):
    """A complete ISO 8601 timestamp -> epoch seconds; None for anything else."""
    if not isinstance(s, str) or not COMPLETE_TS.fullmatch(s):
        return None
    try:
        return int(_fromiso(s).timestamp())
    except ValueError:
        return None


def grant_kind(g):
    """Claude Code's own grouping: a grant that gives back weekly usage is a Fable reset, else its declared type, else what it clears."""
    if g.get("gives_back_weekly") is True:
        return "fable"
    if g.get("type") in ("session", "weekly", "full"):
        return g["type"]
    cl = g.get("clears")
    if isinstance(cl, list) and cl:
        five, other = "five_hour" in cl, any(x != "five_hour" for x in cl)
        return "session" if five and not other else "weekly" if other and not five else "full"
    return "other"


def parse_cedar(block, now):
    """The `cedar_ember` block of the usage response -> {"eligible": bool, "grants": [{id, kind, left, endsAt}]}, or None when the shape is not understood
    (no reading). Absent/null or eligible:false is a reading with no credits. Grants kept: id matches [a-z0-9_-]{1,40}, integer resets_left >= 0, not paused,
    not usable_now:false, ends_at absent or a complete timestamp still in the future."""
    if block is None:
        return {"eligible": False, "grants": []}
    if not isinstance(block, dict) or not isinstance(block.get("eligible"), bool):
        return None
    if not block["eligible"]:
        return {"eligible": False, "grants": []}
    raw, out = block.get("grants"), []
    for g in raw if isinstance(raw, list) else []:
        if not isinstance(g, dict) or not isinstance(g.get("id"), str) or not GRANT_ID.fullmatch(g["id"]):
            continue
        left, paused = g.get("resets_left"), g.get("paused")
        if not isinstance(left, int) or isinstance(left, bool) or left < 0 or paused is not False and paused is not None or paused:
            continue
        if g.get("usable_now") is False:
            continue
        ends = g.get("ends_at")
        end = None
        if ends is not None:
            end = _iso(ends)
            if end is None or end <= now:
                continue
        out.append({"id": g["id"], "kind": grant_kind(g), "left": left, "endsAt": end, "usable": g.get("usable_now") is True})
    nid = block.get("next_grant_id")
    return dict({"eligible": True, "grants": out}, **({"nextId": nid} if isinstance(nid, str) and GRANT_ID.fullmatch(nid) else {}))


def parse_usage(j, now):
    return parse_cedar(j.get("cedar_ember"), now) if isinstance(j, dict) else None


APP_SEATS = os.path.join(HOME, ".claude-app-seats")     # the desktop app's saved per-seat logins (claude-app-rotator.ps1)
SCOPE_HOLD = 7 * DAY        # a seat whose only token cannot read credits (a setup-token) is asked again after a week, not every 6 h; the hold lapses sooner when the seat's app login or token.txt changes (cred_sig)
NOTE_SCOPE = "Reset credits need a full Claude login (not a setup-token)"
NOTE_APP_EXPIRED = "app login expired; open the app on this seat to refresh"
NOTE_PENDING = "waiting for this seat's first usage probe"
NOTE_APP_ORG = "app login is for another organization; open the app on this seat to refresh"
NOTE_LOGIN_BUSY = "The saved app login could not be read on repeated attempts. Credits may be out of date."
NOTE_APP_UNREADABLE = "the app login on this seat could not be read; open the app on this seat to sign in again"
CREDITS_PENDING_RETRY = 15 * 60      # an app login whose organization is not recorded yet is asked again in 15 min, not after the 6 h read interval
CREDITS_PENDING_TRIES = 4            # ... for this many consecutive pending reads; after that (a seat that never gets probed) it is the 6 h read interval again, unless credits_tick sees its organization recorded


def cred_sig(label):
    """A short string that changes when the seat's credential sources change: the existence and st_mtime_ns of every file that decides which token app_login
    and seat_token use (the app seat's config.json, owner-uuid.txt, meta.txt and email.txt; the CLI seat's token.txt and email.txt), "0" for a missing file. Only the
    files' metadata is read, never their contents. A capture writes owner-uuid.txt last, so a read that lands mid-capture is held against an incomplete login and
    lapses again when it completes."""
    out = []
    app, cli = os.path.join(APP_SEATS, label), os.path.join(ROOT, label)
    for path in (os.path.join(app, "config.json"), os.path.join(app, "owner-uuid.txt"), os.path.join(app, "meta.txt"), os.path.join(app, "email.txt"),
                 os.path.join(cli, "token.txt"), os.path.join(cli, "email.txt")):
        try:
            out.append(str(os.stat(path).st_mtime_ns))
        except OSError:
            out.append("0")
    return ":".join(out)


def scope_lapsed(e, label):
    """True when the entry holds a scope refusal (NOTE_SCOPE with a hold) recorded against other credentials than the seat has now (no "sig" counts as other)."""
    return e.get("note") == NOTE_SCOPE and (e.get("hold") or 0) > 0 and e.get("sig") != cred_sig(label)


def hold_of(e, label):
    """The entry's effective hold time: its `hold`, or 0 when it is a scope hold whose credentials have changed since (the seat is asked again now)."""
    return 0 if scope_lapsed(e, label) else (e.get("hold") or 0)


def app_login(label, run=run_bounded):
    """The seat's full desktop-app login, READ-ONLY, when the app saved one for the SAME account: its email matches the seat's email.txt, the
    helper took it from a snapshot pinned to the app seat's owner-uuid.txt (and only that account's entries), and its organization is the one
    the CLI seat's own probe recorded (usage-cache org). ("ok", token) while unexpired, ("expired", None), ("pending", None) when the login is this
    account's but the seat's organization is not recorded yet (it cannot be tied to the seat, so it is not used, and the setup-token must not be tried
    instead: it can only be refused for its scope), ("org", None) when it is this account's but has no entry for the seat's organization (the same:
    never used, never the setup-token, but not retried soon, since the probe cannot change it), ("unreadable", None) when the helper says a login is saved and was read but could not be
    decrypted (it will not be, until the app signs in again: the seat gets a note saying so), ("fail", None) when the login belongs to the seat (owner and organization
    are known) but the helper could not tell (timed out, could not run, answered "busy" or something unreadable): not a reason to try the setup-token, nor
    to hold the seat, just an ordinary failed read, or (None, None) when there is none or anything does not match. The setup-token in token.txt cannot read reset
    credits (scope user:profile); this login can. Decrypting it takes AES-GCM, which Python's stdlib lacks, so app-login-token.ps1 does it and
    prints the token on stdout; it never refreshes a token and never writes a file. The token is never logged or stored.
    The two cheap identity files are checked BEFORE the helper runs, so nothing is decrypted that could not be used: no owner-uuid.txt means no login can be tied
    to the seat (None), and an unknown organization is "pending" (the login's own state, expired or not, is only learned once the organization is recorded)."""
    app = os.path.join(APP_SEATS, label)
    if os.name != "nt" or not os.path.isfile(os.path.join(app, "config.json")):
        return None, None
    want = _read(os.path.join(ROOT, label, "email.txt")).lower()
    m = re.search(r"(?:^|\s)account=(\S+@\S+)", _read(os.path.join(app, "meta.txt")))
    have = (_read(os.path.join(app, "email.txt")) or (m.group(1) if m else "")).lower()
    if not want or want != have:
        return None, None
    owner, org = _read(os.path.join(app, "owner-uuid.txt")), claude_org(label)
    if not owner:
        return None, None               # cannot be tied to this seat: never used, so never decrypted
    if not org:
        return "pending", None          # this account's own login, its organization not recorded yet: wait for the probe to record it, decrypting nothing meanwhile
    try:
        r = run(["pwsh", "-NoProfile", "-NonInteractive", "-File", os.path.join(HERE, "app-login-token.ps1"), "-Seat", label, "-Org", org, "-KeepPriority"], stdin=subprocess.DEVNULL,
                timeout=60, creationflags=CHILD_FLAGS)
        j = json.loads(r.stdout.decode("utf-8", "replace"))
    except (OSError, subprocess.SubprocessError, ValueError):
        return "fail", None             # the login is this seat's, the helper could not say: a failed read, never the setup-token
    state = j.get("state") if isinstance(j, dict) else None
    if state == "ok":
        if not isinstance(j.get("token"), str) or not j["token"]:
            return "fail", None
        if j.get("accountUuid") != owner:
            return None, None           # another account's login: never used
        if str(j.get("orgUuid") or "").lower() != org.lower():
            return "org", None
        return "ok", j["token"]
    if state == "org":                  # the helper looked only at the seat's organization and found no entry for it
        return "org", None
    if state == "expired":
        return "expired", None
    if state == "unreadable":           # the helper read the saved login and could not decrypt it: lasting, unlike a timeout or "busy" (files not readable just now)
        return "unreadable", None
    return (None, None) if state == "none" else ("fail", None)      # "none": no login for this seat; anything else: the helper could not tell


def seat_token(label, login=app_login):
    """(token for the credit calls or None, why not): the app login when it is usable, else token.txt; an expired app login says so, and so does one whose
    seat organization is not known yet ("pending"), has no entry for it ("org"), was read but could not be decrypted ("unreadable") or could not be read just now ("fail"): no fallback to token.txt for those, which cannot read
    credits and would only earn a week-long scope hold."""
    st, tok = login(label)
    if st == "ok":
        return tok, None
    if st in ("expired", "pending", "org", "unreadable", "fail"):
        return None, st
    return _read(os.path.join(ROOT, label, "token.txt")) or None, None


def token_seats():
    """The Claude seat labels that have a token file (the same one the rotator uses)."""
    return sorted(os.path.basename(os.path.dirname(f)) for f in glob.glob(os.path.join(ROOT, "*", "token.txt")) if os.path.basename(os.path.dirname(f))[:1] not in "._")


def read_credits(label, now, fetch=http_json, ver=None, login=app_login):
    """One GET of the seat's reset credits -> (state, reading): "ok" (reading), "rl" (429), "scope" (403: the token cannot read credits, a
    setup-token), "auth" (other 401/403), "expired" (the seat's app login has expired), "pending" (it has an app login but the seat's organization is
    not recorded yet: nothing is sent), "org" (its app login has no entry for the seat's organization: nothing is sent), "unreadable" (its app login is saved but cannot be decrypted: nothing is sent), "none" (no token), "fail" (the call failed, or the
    helper gave no usable answer just now: nothing is held). The seat's full app login is used when it has one (seat_token). The token stays in
    this function: never logged, stored or returned."""
    tok, why = seat_token(label, login)
    if why in ("expired", "pending", "org", "unreadable", "fail"):
        return why, None
    if not tok:
        return "none", None
    req = urllib.request.Request(CREDITS_URL, headers={"authorization": "Bearer " + tok, "anthropic-beta": "oauth-2025-04-20",
                                                       "user-agent": "claude-cli/%s (external, cli)" % (ver or CLI_FALLBACK)})
    try:
        code, j = fetch(req)
    except Exception as e:   # shortcut: whatever a fetch raises is a failed read; only its type is kept
        return "fail", type(e).__name__
    if code == 429:
        return "rl", None
    if code == 403 and "scope requirement" in json.dumps(j):
        return "scope", None
    if code in (401, 403):
        return "auth", None
    r = parse_usage(j, now) if code == 200 else None
    return ("ok", dict(r, ts=int(now))) if r else ("fail", None)


# ---------------------------------------------------------------- Claude Apply reset (owner-approved: one button per kind; the server picks the grant)

RESET_KINDS = ("fable", "full", "weekly", "session")      # the kinds the page may ask for, in button order; "other" grants get no button
RESET_URL = "https://api.anthropic.com/api/organizations/%s/reset_rate_limits"
CONSUME_TIMEOUT = 25
SEND_SETTLE = 2 * CONSUME_TIMEOUT + 10      # a heuristic: s after a send's stamp by which it has most likely landed or failed (the POST's connect and read timeouts, each CONSUME_TIMEOUT, plus a margin)
UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def usable_grants(entry, kind, now):
    """The grants of `kind` an Apply may use, soonest expiry first (no expiry last): usable_now, resets left, unexpired. As in T3 Code's reader, nothing is
    usable unless the reading named a next grant that is itself usable. `entry` is a seat's provider-cache credits entry."""
    if not entry.get("eligible"):
        return []
    gs = [g for g in entry.get("grants") or [] if g.get("usable") and g["left"] > 0 and (g["endsAt"] is None or g["endsAt"] > now)]
    if not any(g["id"] == entry.get("nextId") for g in gs):
        return []
    return sorted((g for g in gs if g["kind"] == kind), key=lambda g: (g["endsAt"] is None, g["endsAt"] or 0))


def spend_grant(cache, seat, gid, now, prev_send=None):
    """Take one reset off grant `gid` in the provider cache's reading of `seat`, dropping the grant at 0: a confirmed claim spent it, and the next read (which
    replaces the grants) may be refused by a hold. Without this the spent grant stays offered with its old count, and the next Apply would mint a new request id for it.
    `prev_send` is given for an `alreadyRedeemed` answer: the claim landed on an EARLIER send than the one just answered, so it is the time of the latest send before
    that one (the claim's `sentAt` as it stood before this send; `at` for a claim saved without one). A reading taken more than SEND_SETTLE s after it
    (a heuristic, see there) is trusted to show the spend already and is left as it is; any other is decremented. The server's next read is the final check: taking one
    grant too many off a reading is repaired by it, leaving a spent grant on offer is not. A fresh `redeemed` passes none: the spend just happened.
    The reading's `nextId` (the grant its gate in usable_grants requires) goes with a grant that is dropped: left naming it, every other grant of the reading
    would read as unusable until the next read. It moves to the grant the gate would pick next, the usable one that expires soonest (none last), and is
    dropped when no usable grant is left."""
    e = (cache.get("credits") or {}).get(seat)
    if not isinstance(e, dict):
        return
    if isinstance(prev_send, (int, float)) and (e.get("ts") or 0) > prev_send + SEND_SETTLE:
        return
    e["grants"] = [dict(g, left=g["left"] - 1) if g.get("id") == gid else g for g in e.get("grants") or []]
    e["grants"] = [g for g in e["grants"] if g.get("id") != gid or g["left"] > 0]
    if e.get("nextId") == gid and not any(g.get("id") == gid for g in e["grants"]):
        live = sorted((g for g in e["grants"] if g.get("usable") and g["left"] > 0 and (g["endsAt"] is None or g["endsAt"] > now)),
                      key=lambda g: (g["endsAt"] is None, g["endsAt"] or 0))
        if live:
            e["nextId"] = live[0]["id"]
        else:
            e.pop("nextId", None)


def claude_org(label):
    """The seat's organization uuid, as the rotator's probe and proxy record it (usage-cache*.json data.org, from the anthropic-organization-id header); '' when unknown."""
    for suf in ("", "-fable"):
        try:
            with open(os.path.join(ROOT, label, "usage-cache%s.json" % suf), encoding="utf-8-sig") as fh:
                o = (json.load(fh).get("data") or {}).get("org")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(o, str) and UUID.fullmatch(o.strip()):
            return o.strip()
    return ""


def reset_refusal(label, tok, why, org):
    """The result a claim is turned away with before anything is sent (`tok`, `why` from seat_token, `org` from claude_org), or None when it can be sent."""
    if why in ("expired", "org", "unreadable"):
        return {"outcome": "error", "text": "Seat %s: %s." % (label, {"expired": NOTE_APP_EXPIRED, "org": NOTE_APP_ORG, "unreadable": NOTE_APP_UNREADABLE}[why])}
    if why == "fail":
        return {"outcome": "error", "text": "Seat %s: its app login could not be read just now. Try again in a minute." % label}
    if not tok or not org:
        return {"outcome": "error", "text": "Seat %s is not signed in, or its organization is not known yet. Use Refresh, then try again." % label}
    return None


def consume_reset(label, kind, gid, rid, fetch, ver=None, login=app_login, token=None):
    """One claim of grant `gid` with idempotency key `rid` -> ({"outcome", "text"}, settled). Not settled (False: no answer, a 5xx, `unavailable`) means the
    claim may or may not have landed: the caller keeps `rid` so a retry addresses the same claim. None (429, 401/403, no token or organization) means this
    call was turned away before it reached the claim: it settles a new claim, but says nothing about an earlier unconfirmed one with the same `rid`. `token` is
    the seat's token when the caller already resolved it (claude_reset does, before it stamps the send); otherwise it is resolved here. The
    token stays in this function: never logged, stored or returned."""
    (tok, why), org, name = (token, None) if token else seat_token(label, login), claude_org(label), CREDIT_KINDS[kind]
    refused = reset_refusal(label, tok, why, org)
    if refused:
        return refused, None
    req = urllib.request.Request(RESET_URL % org, method="POST", data=json.dumps({"program": "cedar_ember", "grant_id": gid, "request_id": rid}).encode("utf-8"),
                                 headers={"authorization": "Bearer " + tok, "anthropic-beta": "oauth-2025-04-20", "content-type": "application/json",
                                          "user-agent": "claude-cli/%s (external, cli)" % (ver or CLI_FALLBACK)})
    try:
        code, j = fetch(req)
    except Exception as e:   # shortcut: whatever a fetch raises is an unanswered claim; only its type is kept
        code, j = 0, type(e).__name__
    if code == 429:
        return {"outcome": "error", "text": "Claude is rate limiting resets. Try again later."}, None
    if code in (401, 403):
        return {"outcome": "error", "text": "Seat %s needs to sign in to Claude again." % label}, None
    res = j.get("result") if code == 200 and isinstance(j, dict) else None
    done = {"reset": ("redeemed", "%s applied to seat %s." % (name, label)),
            "already_used": ("alreadyRedeemed", "That reset was already applied; nothing more was used."),
            "not_limited": ("nothingToReset", "Seat %s had nothing to reset right now." % label),
            "cooldown": ("error", "Claude resets are cooling down. Try again later."),
            "ineligible": ("noCredit", "Claude says seat %s has no %s to apply." % (label, name.lower()))}
    if isinstance(res, str) and res in done:
        return {"outcome": done[res][0], "text": done[res][1]}, True
    why = "Claude did not confirm it" if res == "unavailable" else "HTTP %s" % code if code else "Claude could not be reached"
    return {"outcome": "error", "text": "The reset on seat %s is unconfirmed (%s). If the seat is still limited in a minute, apply it again: the retry "
                                        "cannot use a second reset." % (label, why)}, False


def settle_awaits(pending, codex):
    """(pending, seats cleared): `pending` without each "await" mark whose seat has a reading in `codex` newer than the mark. An await mark is a reset the script
    confirmed whose follow-up read failed, so the page still shows the pre-reset reading: the first reading taken after it replaces that, and Apply is safe again.
    A mark without "await" is never touched: a reading proves nothing about an unconfirmed reset (see Store.codex_reset)."""
    out, cleared = {}, []
    for seat, m in pending.items():
        if isinstance(m, dict) and m.get("await") and ((codex.get(seat) or {}).get("ts") or 0) > (m.get("at") or 0):
            cleared.append(seat)
        else:
            out[seat] = m
    return out, sorted(cleared)


def lift_awaits(codex, seen):
    """Lift each await mark that `codex` (seat readings) settles, in one pcache transaction over the marks as they are NOW, so a mark cleared and replaced
    meanwhile is judged on its own `at` (a newer reset's mark is never lifted by a reading older than it). `seen` is the caller's earlier view of the marks: with
    no await mark there, no transaction is taken. Called by sample() on the cache readings, and by Store.take() on the reading merged with the session logs,
    which can be newer than any cache. -> the seats lifted."""
    if not codex or not any(isinstance(m, dict) and m.get("await") for m in (seen or {}).values()):
        return []
    with pcache_txn() as c:
        pend, cleared = settle_awaits(c.get("codex_pending") or {}, codex)
        if cleared:
            c["codex_pending"] = pend
    for label in cleared:
        applog("codex reset: seat %s reading after the reset arrived; Apply back on" % label)
    return cleared


GEMINI_EVERY = 240          # s: under SAMPLE_EVERY, so the sampler always reads again, but a Refresh moments before a sample is not asked twice


def _live_error(pid, cache, exc):
    applog("sample: %s read failed: %s: %s" % (pid, type(exc).__name__, exc))
    lg = (cache.get(pid) or {}).get("lg")
    return {"ok": False, "note": "%s usage unavailable (%s)" % (pid.capitalize(), type(exc).__name__), **({"lg": lg} if lg else {})}


def _live_grok(rec, cache, now, force):
    try:
        seat = read_live("grok", "grok", fetch_grok, GROK_EVERY, now, force, cache)
    except Exception as e:              # one provider's surprise must not cost the whole sample: it becomes that provider's note (not cached, so the next sample retries)
        seat = _live_error("grok", cache, e)
    if seat:
        rec["grok"] = {"grok": seat}


def _live_muse(rec, cache, now, force):
    try:
        seat = read_live("muse", "muse", fetch_muse, MUSE_EVERY, now, force, cache)
    except Exception as e:
        seat = _live_error("muse", cache, e)
    if seat:
        rec["muse"] = {"muse": seat}
        if seat.get("plan"):
            cache.setdefault("pnote", {})["muse"] = "Plan: " + seat["plan"]
        elif seat.get("ok") is not False and not seat.get("idle"):
            cache.get("pnote", {}).pop("muse", None)        # a good read that names no plan: the old plan is gone, not still true
    else:
        rec["muse"] = {}        # no `muse` on PATH: an empty map, like Codex's once its homes are gone, so latest_of lets this newest snapshot retire the old account (no tab)
        cache.get("pnote", {}).pop("muse", None)        # and its cached plan note goes with it


def _live_kimi(rec, cache, now, force):
    try:
        seat = read_live("kimi", "kimi", fetch_kimi, KIMI_EVERY, now, force, cache, kimi_login_stamp)
    except Exception as e:
        seat = _live_error("kimi", cache, e)
    if seat:
        rec["kimi"] = {"kimi": seat}


def _live_gemini(rec, cache, now, force):
    c = cache.get("gemini_read") or {}
    if not force and c.get("at") and now - c["at"] < GEMINI_EVERY:
        seat, why = c.get("seat"), c.get("why") or ""
    else:
        try:
            seat, why = read_gemini_any(now)    # one short call to Google (the app's own login)
        except Exception as e:
            applog("sample: gemini read failed: %s: %s" % (type(e).__name__, e))
            seat, why = None, "Antigravity usage unavailable (%s)" % type(e).__name__
        cache["gemini_read"] = json.loads(json.dumps({"at": int(now), "seat": seat, "why": why}))      # the address stays in the provider cache, as the cache's own emails do
    seat = json.loads(json.dumps(seat)) if seat else seat       # a copy: the email is taken out of it below, and must stay in the cached one
    if seat:
        email = seat.pop("email", None)             # before the seat is recorded: no address lands in the usage history
        if isinstance(email, str) and email:
            cache.setdefault("emails", {}).setdefault("gemini", {})["antigravity"] = email
        elif isinstance((cache.get("emails") or {}).get("gemini"), dict):
            cache["emails"]["gemini"].pop("antigravity", None)      # an identity this read did not establish is shown as unknown, never a stale or foreign one
        cache.setdefault("notes", {})["gemini"] = {}
        rec["gemini"] = {"antigravity": seat}
        if seat.get("plan"):
            cache.setdefault("pnote", {})["gemini"] = "Plan: " + seat["plan"]
    else:                               # not readable: recorded as a failed read, so the history marks the outage (carry_good, the rates and the profile need the failure
        cache.setdefault("notes", {})["gemini"] = {"antigravity": why}      # records to bridge a short one and break at a long one); the last good reading stays on show (latest_of), its age the Read column
        rec["gemini"] = {"antigravity": {"ok": False, "note": why}}


LIVE = {"grok": _live_grok, "muse": _live_muse, "kimi": _live_kimi, "gemini": _live_gemini}      # the providers read over the network or a child process, in the order the page lists them


def run_live(pids, rec, cache, now, force):
    """The live providers' reads, one thread each (every one bounded by its own timeouts): the wall clock is the slowest, not the sum. Each writes its own keys of `rec`
    and `cache` (`setdefault` on the shared parents is atomic), so no lock is needed."""
    def one(pid):
        try:
            LIVE[pid](rec, cache, now, force)
        except Exception as e:   # shortcut: each reader catches its own; this is only the last net, so one thread's surprise never loses the others' readings
            applog("sample: %s read crashed: %s: %s" % (pid, type(e).__name__, e))
    ts = [threading.Thread(target=one, args=(p,), daemon=True) for p in pids]
    for t in ts:
        t.start()
    for t in ts:
        t.join()


def provider_view(cache, pid):
    """One live provider's reading and its own metadata, never a sibling's. Keep empty parent maps, so _merge adds a first
    address or note without replacing another provider's newly added one."""
    key = "gemini_read" if pid == "gemini" else pid
    view = {key: cache[key]} if key in cache else {}
    for section in ("emails", "notes", "pnote"):
        values = cache.get(section) or {}
        view[section] = {pid: values[pid]} if isinstance(values, dict) and pid in values else {}
    return view


def refresh_live(pid, now):
    """One live provider read, forced, into the provider cache (the slow part of refreshing that provider); sample() then finds it fresh and does not read it again."""
    before = load_pcache()
    cache = json.loads(json.dumps(before))
    LIVE[pid]({}, cache, now, True)
    try:
        pcache_merge(before, cache, refreshed=pid)
    except PcacheError as e:
        applog("refresh: provider cache not updated: %s" % e)


def sample_live(now, force, only):
    """Stage the slow network and child-process reads privately, holding neither the Store lock nor the provider-cache lock."""
    pids = [p for p in LIVE if only is None or p in only]
    before = load_pcache()
    cache, readings = json.loads(json.dumps(before)), {}
    run_live(pids, readings, cache, now, force)
    return pids, before, cache, readings


def sample(now, force=False, only=None, *, staged=None):
    """One reading of every provider -> the record to save. `only` (a set of provider ids) limits the live reads (Grok, Muse, Kimi, Gemini) to those: the others are not read
    and not recorded this time, and keep their cached values. None reads them all. The server stages the live reads before taking its lock."""
    rec = {"t": int(now), "s": read_claude()}
    try:
        cache, intact = load_pcache(strict=True), True
    except PcacheError:                         # no login is remembered this time: newest_codex takes the time of a change from the history, and the saved logins are left alone below
        cache, intact = {}, False
    codex, cemails = read_codex(logins=codex_logins(cache, {}, now))
    logins = codex_logins(cache, cemails, now)
    for label, fresh in (cache.get("codex_fresh") or {}).items():     # a reading taken after an applied reset, until the cache catches up
        if label in codex and of_login(fresh, (logins.get(label) or {}).get("since")) and (fresh.get("ts") or 0) > (codex[label].get("ts") or 0):
            codex[label] = dict(fresh)
    for label, seat in codex.items():
        if (logins.get(label) or {}).get("since"):
            seat["lg"] = logins[label]["since"]
    lift_awaits(codex, cache.get("codex_pending"))      # its own transaction: the merge below neither re-adds nor drops a mark
    if codex or codex_homes_gone():     # recorded even when empty once the last saved home is removed: that snapshot must win in latest_of over the older seats
        rec["codex"] = codex
    pids, before, after, readings = sample_live(now, force, only) if staged is None else staged
    try:
        with pcache_txn() as current:
            if codex:
                if intact:
                    _merge(current.setdefault("codex_login", {}), cache.get("codex_login") or {}, logins)
                _merge(current.setdefault("emails", {}).setdefault("codex", {}), (cache.get("emails") or {}).get("codex") or {}, cemails)
            for pid in pids:
                old = provider_view(before, pid)
                if provider_view(current, pid) != old:
                    # A refresh or another sample landed during these reads. Even two reads in the same second can differ.
                    # Keep that writer's whole provider (including its identity and plan), and do not append a stale history point.
                    readings.pop(pid, None)
                    continue
                _merge(current, old, provider_view(after, pid))
    except PcacheError as e:                    # the provider cache is unreadable and was left alone: this sample's Claude reading is still worth recording
        applog("sample: provider cache not updated: %s" % e)
    rec.update(readings)
    return rec


# ---------------------------------------------------------------- seat weights

WCFG = {}     # set by set_weights(): {"seat": {pid: {label: w}}, "plan": {pid: {plan: w}}, "plans": {pid: {label: plan as the provider reports it}}}


def _wmap(x):
    """{provider: {key: weight}} from a config value; only finite numbers >= 0 are kept."""
    return {p: {str(k): float(v) for k, v in m.items() if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < math.inf}
            for p, m in (x.items() if isinstance(x, dict) else ()) if isinstance(m, dict)}


def read_weights_cfg(cfg=None):
    """seatWeights and planWeights from rotator.local.json (next to this script): {"seat": {...}, "plan": {...}}, empty when absent or unreadable."""
    try:
        with open(cfg or os.path.join(HERE, "rotator.local.json"), encoding="utf-8-sig") as fh:
            j = json.load(fh)
    except (OSError, ValueError):
        j = None
    j = j if isinstance(j, dict) else {}
    return {"seat": _wmap(j.get("seatWeights")), "plan": _wmap(j.get("planWeights"))}


def set_weights(w):
    WCFG.clear()
    WCFG.update(w or {})


def wt(pid, label):
    """(weight, source) of one seat, the weight counting it as that many regular seats: seatWeights, else planWeights for the seat's detected plan, else 1.
    source is "seatWeights", "plan <name>" or None."""
    v = ((WCFG.get("seat") or {}).get(pid) or {}).get(label)
    if v is not None:
        return v, "seatWeights"
    plan = ((WCFG.get("plans") or {}).get(pid) or {}).get(label)
    pw = (WCFG.get("plan") or {}).get(pid) or {}
    v = pw.get(plan) if plan else None
    if v is None and plan:
        v = next((x for k, x in pw.items() if k.lower() == plan.lower()), None)
    return (v, "plan " + plan) if v is not None else (1.0, None)


# ---------------------------------------------------------------- history maths

def util_at(seat, key, t):
    """Fraction used at time t; 0 once the window's reset has passed, even if the reading is older."""
    u = seat.get(key)
    if u is None:
        return None
    r = seat.get(key + "r")
    if r and t >= r:
        return 0.0
    return min(max(u, 0.0), 1.0)


def _counted(rec, key, t, pid):
    """[(weight, used fraction)] of the seats one history record counts for window `key` at time `t`: a seat of weight 0, or one with no reading, is left out."""
    return [(w, u) for label, s in seats_of(rec, pid).items() if (w := wt(pid, label)[0]) > 0 and (u := util_at(s, key, t)) is not None]


def remaining(rec, key, t=None, pid="claude"):
    """(pooled % left, seat count) for one history record; a seat counts as its weight (wt) x 100 %, so the pool's cap is 100 x the sum of the weights.
    A seat of weight 0 is left out."""
    us = _counted(rec, key, rec["t"] if t is None else t, pid)
    return sum(w * (1 - u) for w, u in us) * 100, len(us)


def _step(sa_all, sb_all, key, pid="claude"):
    """Fraction of one account used between two consecutive records, summed over accounts, each seat times its weight."""
    total = 0.0
    for label, sb in sb_all.items():
        sa, w = sa_all.get(label), wt(pid, label)[0]
        if not sa or w <= 0 or sa.get(key) is None or sb.get(key) is None:
            continue
        if (sa.get("lg") or 0) != (sb.get("lg") or 0):      # the home changed account in between: two accounts' figures, not use
            continue
        ra, rb = sa.get(key + "r") or 0, sb.get(key + "r") or 0
        # A reset: both resets exist and moved forward >1h (>2h for Muse: its resets come from hour-rounded text ("in 1d 23h"), so two reads a whole number of hours apart can differ by up to an hour with no reset), or the earlier read has none, the later one does and the use fell to under half the earlier use (a small dip is not a reset). A missing earlier reset alone is not one: it can be a read whose reset text did not parse, and counting it faked a whole window of use in one step. So a real reset whose new use is at least half the earlier use, after a read with no reset, is not counted (a deliberate undercount).
        gap = 7200 if pid == "muse" else 3600
        if (ra and rb > ra + gap) or (not ra and rb and sb[key] < sa[key] / 2):
            total += w * sb[key]
        else:
            total += w * max(0.0, sb[key] - sa[key])
    return total


def prep(hist, key, pid="claude"):
    """Times and a running total of use, so a burn rate over any span is two lookups."""
    ts, cum = [h["t"] for h in hist], [0.0]
    for a, b in zip(hist, hist[1:]):
        cum.append(cum[-1] + _step(seats_of(a, pid), seats_of(b, pid), key, pid))
    return ts, cum


def burn_p(p, hours, now):
    """% of one regular seat used per hour over the last `hours` up to `now` (a weighted seat counts its weight), or None with under 15 min of history."""
    ts, cum = p
    hi = bisect.bisect_right(ts, now) - 1
    lo = bisect.bisect_left(ts, now - hours * 3600)
    if lo > 0:
        lo -= 1                      # the record just before the span anchors its start
    if hi - lo < 1:
        return None
    span = (ts[hi] - ts[lo]) / 3600
    if span < 0.25:
        return None
    return (cum[hi] - cum[lo]) * 100 / span


def burn(hist, key, hours, now, pid="claude"):
    return burn_p(prep(hist, key, pid), hours, now)


def hour_profile(rows, wid, pid="claude", gap=DAY):
    """Typical-day profile: expected %/h of one account for each local hour of the day (24 numbers) and its mean, or None with under 24 h of history.
    Each step between two consecutive records (reset-aware, as burn is) is spread over the hours it spans by time; the profile for an hour is the
    use that fell in it divided by the time covered for that hour in days, so a day with no records for an hour does not count as a day of zero use.
    A step longer than `gap` is skipped (its use cannot be placed), and so is a step with an end that measures no seat for this window (a failed read left as a gap by
    carry_good: its time is not covered, not an hour of zero use); an hour with under 30 min covered gets the overall mean."""
    drop, cov = [0.0] * 24, [0.0] * 24
    for a, b in zip(rows, rows[1:]):
        ta, tb = a["t"], b["t"]
        if tb <= ta or tb - ta > gap or not (remaining(a, wid, pid=pid)[1] and remaining(b, wid, pid=pid)[1]):
            continue
        d = _step(seats_of(a, pid), seats_of(b, pid), wid, pid) * 100
        t = ta
        while t < tb:
            lt = time.localtime(t)
            nxt = min(tb, t + 3600 - lt.tm_min * 60 - lt.tm_sec)
            drop[lt.tm_hour] += d * (nxt - t) / (tb - ta)
            cov[lt.tm_hour] += nxt - t
            t = nxt
    if sum(cov) < DAY:
        return None
    mean = sum(drop) * 3600 / sum(cov)
    prof = [drop[h] * 3600 / cov[h] if cov[h] >= 1800 else mean for h in range(24)]
    return prof, sum(prof) / 24


def project(seats, rate, now, horizon=14 * DAY, step=600):
    """Python twin of quotaProject in usage-sim.js (pooled quota left, soonest-reset seat drains first); `rate` is %/h of one regular seat, or 24 of them by local hour.
    A seat's optional "w" (default 1) is how many regular seats it counts as: it holds that much, and its use is drained in those units; weight 0 is left out."""
    ss = [{"used": s.get("used") or 0, "reset": s.get("reset") or None, "period": s["period"] if (s.get("period") or 0) > 0 else 0, "w": s.get("w", 1)}
          for s in seats if s.get("w", 1) > 0]
    for s in ss:
        while s["reset"] and s["period"] and s["reset"] <= now:
            s["reset"] += s["period"]
    pts, empty, anyrate = [], None, (any(r > 0 for r in rate) if isinstance(rate, list) else rate > 0)
    t = now
    while t <= now + horizon:
        for s in ss:
            while s["reset"] and s["period"] and s["reset"] <= t:
                s["used"] = 0
                s["reset"] += s["period"]
        left = sum(s["w"] * (1 - s["used"]) for s in ss) * 100
        pts.append((t, round(left, 1)))
        if empty is None and anyrate and left < 0.05:
            empty = t
        a = t
        while a < t + step:         # split at every reset inside the step: a run-out before a reset is recorded, none is when the reset comes first
            b = min([t + step] + [s["reset"] for s in ss if s["reset"] and s["period"] and s["reset"] > a])
            r = rate
            if isinstance(rate, list):          # a profile is split the same way at every local-hour boundary, each piece taking the rate of the hour it starts in
                lt = time.localtime(a)
                b, r = min(b, a + 3600 - lt.tm_min * 60 - lt.tm_sec), rate[lt.tm_hour]
            drain = r / 100 * (b - a) / 3600 if r > 0 else 0
            lf = sum(s["w"] * (1 - s["used"]) for s in ss)
            if empty is None and drain > 0 and drain >= lf - 0.0005:
                empty = a + int((b - a) * min(1, lf / drain) + 0.5)
            for s in sorted(ss, key=lambda s: s["reset"] or math.inf):
                if drain <= 0:
                    break
                take = min(s["w"] * (1 - s["used"]), drain)
                s["used"] += take / s["w"]
                drain -= take
            for s in ss:
                while s["reset"] and s["period"] and s["reset"] <= b:
                    s["used"] = 0
                    s["reset"] += s["period"]
            a = b
        t += step
    return pts, empty


def _roll(r, period, now):
    """The next reset after `now`, moving a stale one forward by whole periods."""
    if r and period and r <= now:
        r += period * math.ceil((now - r + 1) / period)
    return r


def _num(x, nd=1):
    return None if x is None else round(x, nd)


def prov_spec(pid, seats):
    """(name, [(window id, label, default period s)], [(limit window id, limit label)]); Gemini's windows are whatever its seat reports."""
    name, wins, lims = PROVIDERS[pid]
    if wins is None:
        wins = [(w, lbl, 18000) for s in seats.values() for w, lbl in (s.get("n") or {}).items()]
        lims = [(w, lbl) for w, lbl, _ in wins]
    return name, wins, lims


def latest_of(hist, pid):
    """The newest record carrying provider `pid`, a recorded one in preference to a rebuilt (b) one. A record that carries the provider with no seats
    at all counts: sample() records Claude as an empty map once its last seat is gone (deleted, or moved under .inactive), and that newer snapshot must
    win over the older ones, or the removed seat stays on show until its history expires. Codex is recorded the same way once its last saved home is
    removed, and Muse as an empty map when the CLI is no longer on PATH. (Grok and Gemini always record their one seat, a failed read as a note.) A failed read's fallback still looks only at records that have seats."""
    key = "s" if pid == "claude" else pid
    rows = [h for h in hist if seats_of(h, pid)]
    present = [h for h in hist if isinstance(h.get(key), dict)]
    rec = next((h for h in reversed(present) if not h.get("b")), present[-1] if present else {"t": 0})
    seats = dict(seats_of(rec, pid))
    for label, s in seats.items():          # a failed read keeps showing the last good one, with the failure as its note
        if s.get("ok") is False:
            for h in reversed(rows):
                x = seats_of(h, pid).get(label)
                if x and (x.get("note") in SIGNED_OUT_NOTES or not of_login(x, s.get("lg"))):
                    break  # a failed probe after logout, or after a login to another account, must not resurrect the old account
                if x and x.get("ok") is not False and x.get("ts"):
                    seats[label] = dict(x, note=s.get("note"))
                    seats[label].pop("idle", None)          # a failure after an idle read is not "idle" (only Muse seats carry the key)
                    break
    return dict(rec, **{"s" if pid == "claude" else pid: seats}) if seats else rec


def carry_good(hist, pid):
    """`hist` with each failed read of provider `pid` replaced by that seat's last good reading before it (latest_of's rule: not ok:false, has a ts; the reading keeps its own
    ts and resets, so util_at still zeroes a window past its reset). A failed read carries no window values, so left as it is the seat drops out of the pool for that record and
    _step loses its use across both adjacent steps; the headline (latest_of) already carries it, and the graph, burn and profile must agree with it. Shallow copies of the
    records that change; the stored history is not touched; a failed read with no good one before it stays as it is. Only within CARRY_MAX of that good reading: across a longer
    outage the carried copy would show no use until recovery, and the whole outage's use would then land in one short step, spiking the burn and slipping past hour_profile's
    gap guard. Past it the failed read stays as it is: a gap that rates and the profile treat as a break (use across it is left unplaced)."""
    key, last, out = "s" if pid == "claude" else pid, {}, []
    for h in hist:
        seats = seats_of(h, pid)
        for label, seat in seats.items():
            if seat.get("note") in SIGNED_OUT_NOTES or not of_login(last.get(label) or {}, seat.get("lg")):
                last.pop(label, None)
        fill = {label: last[label] for label, s in seats.items() if s.get("ok") is False and label in last and h["t"] - last[label]["ts"] <= CARRY_MAX}
        for label, s in seats.items():
            if s.get("ok") is not False and s.get("ts"):
                last[label] = s
        out.append(dict(h, **{key: dict(seats, **fill)}) if fill else h)
    return out


def build_limit(hist, latest, pid, wid, label, now, dflt):
    seats = [(s, w) for label, s in seats_of(latest, pid).items() if (w := wt(pid, label)[0]) > 0 and util_at(s, wid, now) is not None]
    if not seats:
        return None
    rem = remaining(latest, wid, now, pid)[0]
    last, rows = {}, []
    for h in hist:                   # last record in each 15-minute bucket that has this window
        r, cnt = remaining(h, wid, pid=pid)
        if cnt:
            rows.append(h)
            # the 4th element is the capacity of the seats that record counted (the units of lim["cap"]): the page shows each point as a share of ITS OWN pool, so
            # adding or removing a seat later does not rescale the past
            last[h["t"] // BUCKET] = [h["t"], round(r, 1), 1 if h.get("b") else 0, round(sum(w for w, _ in _counted(h, wid, h["t"], pid)) * 100, 2)]
    # the graph holds only records that measure this window, but rates and the profile run over every record where the provider exists: one where no seat measures
    # this window (every read failed past carry_good's limit) is a break there, so use across it is unplaced rather than bridged; before the provider existed there is no
    # record; and the sequence starts at the first record that measures this window, so failed reads before any measurement do not dilute the burn (no use
    # can be placed in them, and counting their time would lower every rate until they leave its span)
    first = rows[0]["t"]
    seq = [h for h in hist if seats_of(h, pid) and h["t"] >= first]
    p = prep(seq, wid, pid)
    lim = {"id": wid, "label": label, "cap": round(sum(w for _, w in seats) * 100, 2), "now": round(rem, 1), "hist": [last[k] for k in sorted(last)],
           "burn": {}, "drain": {}, "seats": []}
    prof = hour_profile(seq, wid, pid)
    if prof:
        lim["profile"], lim["typical"] = [round(x, 2) for x in prof[0]], round(prof[1], 2)
    for w in WINDOWS:
        lim["burn"][str(w)] = _num(burn_p(p, w, now))
        pts = []
        for t in range(int(now), int(first) - 1, -3600):
            b = burn_p(p, w, t)
            if b is not None:
                pts.append([t, round(b, 1)])
        lim["drain"][str(w)] = pts[::-1]
    for s, w in seats:
        period = s.get(wid + "p") or dflt[wid]
        r = s.get(wid + "r")
        lim["seats"].append(dict({"used": util_at(s, wid, now), "reset": None if r is None else int(_roll(r, period, now)),
                                  "period": int(period)}, **({"w": w} if w != 1 else {})))
    if pid == "muse" and any(x["reset"] is None for x in lim["seats"]):
        lim["noProj"] = True    # a Muse reset left unknown (absolute or day-only text): projecting it as never resetting would show a made-up "Empty" time
    return lim


def cap_note(s):
    """A note as a sentence: its first word capitalised when it is a plain lowercase word ("sign-in needed" -> "Sign-in needed"). The stored notes keep their wording
    (some are compared with each other, and an older cache holds the lowercase ones), so the page's text is capitalised here. A file name or a code word is left alone."""
    return s[:1].upper() + s[1:] if isinstance(s, str) and re.match(r"[a-z][a-z-]*(?=[\s:;,]|$)", s) else s


def muse_fill_idle(hist):
    """An idle Muse read (no 5-hour window open, so no usage figures) gets the weekly value of the last real read: idle means no requests, so weekly cannot have moved
    (live history 2026-12-13: weekly identical before and after both idle stretches). Only weekly is carried, never the 5-hour value. Done when the page is built; the stored
    history keeps only what was measured. Carried from the last real read however long ago (owner chose this 2026-12-13: a closed laptop must not hide Weekly).
    shortcut: weekly is assumed unchanged while idle, so use after the last real read, or a shared quota that moves without a 5-hour window, is missed until the next real read; upgrade only if that proves real."""
    last, out = {}, []
    for h in hist:
        seats, fill = h.get("muse") or {}, {}
        if isinstance(seats, dict):
            for label, s in seats.items():
                if s.get("note") in SIGNED_OUT_NOTES or not of_login(last.get(label) or {}, s.get("lg")):      # signed out, or another account since
                    last.pop(label, None)
                if s.get("idle"):
                    if label in last:
                        fill[label] = dict({k: last[label][k] for k in ("w", "wr", "wp") if k in last[label]}, **s)
                elif s.get("ok") is not False and s.get("ts"):
                    last[label] = s
        out.append(dict(h, muse=dict(seats, **fill)) if fill else h)
    return out


def build_provider(hist, pid, emails, now, extra):
    if pid == "muse":
        hist = muse_fill_idle(hist)
    latest = latest_of(hist, pid)
    seats = seats_of(latest, pid)
    if not seats:
        return None
    name, wins, lims = prov_spec(pid, seats)
    accounts = []
    use = {k: v for k, v in ((extra.get("inUse") or {}).get(pid) or {}).items() if k in BADGE and v in seats}      # only a seat this provider shows
    sw = (extra.get("switch") or {}).get(pid) or {}
    for label in sorted(seats):
        s = seats[label]
        a = {"label": label, "email": (emails.get(pid) or {}).get(label), "ok": s.get("ok") is not False,
             "note": cap_note(s.get("note") or ((extra.get("notes") or {}).get(pid) or {}).get(label) or ""), "readAt": int(s["ts"]) if s.get("ts") else None, "windows": []}
        for wid, wlabel, dp in wins:
            status_reset = s.get("fStatusReset", s.get("fr")) if wid == "f" else s.get(wid + "r")
            current_status = not status_reset or now < status_reset
            if pid == "claude" and s.get(wid + "t") == "rejected" and current_status:
                # Settings must see status-only refusals without inventing a chart measurement.
                a.setdefault("statusCaps", []).append({"stat": "rejected", "reset": status_reset})
            u = util_at(s, wid, now)
            if u is None:
                continue
            period = s.get(wid + "p") or dp
            w = {"id": wid, "label": wlabel, "used": u, "reset": None if s.get(wid + "r") is None else int(_roll(s[wid + "r"], period, now))}
            if isinstance(s.get(wid + "t"), str) and current_status:
                w["stat"] = s[wid + "t"]            # a status read before the window reset says nothing about the new one
                if status_reset != s.get(wid + "r"):
                    w["statusReset"] = status_reset
            if s.get(wid + "r") and now >= s[wid + "r"] > ((s.get("fts") if wid == "f" else None) or s.get("ts") or 0):
                w["assumed"] = True         # the reset passed and nothing has been read since (Fable: since its own read, fts): 0 is rolled forward, not measured
            if wid == "f" and s.get("fts"):
                w["readAt"] = int(s["fts"])         # Fable's own read time: it can be days older than the seat's readAt, which follows the session/weekly row
            a["windows"].append(w)
        a["ok"] = a["ok"] and (bool(a["windows"]) or bool(s.get("idle")))      # an idle Muse has no figures yet but is a good read
        a["badges"] = [BADGE[k] for k, v in use.items() if v == label]
        bs = next((x for x in (seats_of(h, pid).get(label) or {} for h in reversed(hist)) if x.get("banked") is not None and of_login(x, s.get("lg"))), {})   # imported log records carry no credits; the account before a new login had its own
        w, wsrc = wt(pid, label)
        if w != 1:
            a["w"], a["wsrc"] = w, wsrc
        plan = ((WCFG.get("plans") or {}).get(pid) or {}).get(label)
        if plan:
            a["plan"] = plan
        if bs:                              # a credit past its expiry is gone, even if the cache is older than that
            live = [x for x in bs.get("bankedList") or [] if x["expiresAt"] > now]
            a["banked"], a["bankedList"] = max(bs["banked"] - (len(bs.get("bankedList") or []) - len(live)), len(live)), live
        cr = ((extra.get("credits") or {}).get(label) or {}) if pid == "claude" else {}
        if cr.get("note") == NOTE_SCOPE:    # this login can never read credits again, so an older reading would stay on the page for good (seat H showed one for 24 days)
            cr = {"note": NOTE_SCOPE}
        if cr.get("ts"):                    # Claude's banked resets come from the read-only usage call, not from history
            a["bankedAt"] = int(cr["ts"])
            gs = sorted((g for g in cr.get("grants") or [] if g["left"] > 0 and (g["endsAt"] is None or g["endsAt"] > now)), key=lambda g: (g["endsAt"] is None, g["endsAt"] or 0))
            if cr.get("eligible") and gs:
                a["banked"] = sum(g["left"] for g in gs)
                a["bankedList"] = [dict({"title": CREDIT_KINDS.get(g["kind"], "Reset"), "expiresAt": g["endsAt"]}, **({"n": g["left"]} if g["left"] > 1 else {})) for g in gs]
        if cr.get("note"):
            a["bankedNote"] = cap_note(cr["note"])
        acts = [r for r in sw if r != "best" and label in sw[r] and use.get("app" if r == "both" else r) != label]
        if pid == "codex" and label in (extra.get("codexPending") or ()):
            a["resetPending"] = True        # its last reset is unconfirmed: no Apply reset until a reading settles it
            a["resetPendingId"] = extra["codexPending"][label]      # the mark the page shows: its Clear names it (a mark from before ids existed is "")
            if label in (extra.get("codexAwait") or ()):
                a["resetAwait"] = True      # the reset was confirmed and only its reading is missing: the page says so instead of "unconfirmed"
        if acts:                            # the switch buttons: roles whose rotator can use this seat, minus the one it already holds
            a["switch"] = acts
        rk = [(k, usable_grants(cr, k, now)) for k in RESET_KINDS] if pid == "claude" and extra.get("claudeReset") else []
        claims = extra.get("claims") or {}
        pend = {k: claims.get("%s:%s" % (label, k)) for k, _ in rk if "%s:%s" % (label, k) in claims}
        if any(gs for _, gs in rk) or pend:  # what the Apply buttons and their dialog need: no grant ids, the server picks the grant again on the click
            # a kind with an unsettled claim stays offered (as a resend of that claim) even when no credit of it is listed any more
            a["resets"] = [dict({"kind": k, "left": sum(g["left"] for g in gs), "endsAt": gs[0]["endsAt"]} if gs else {"kind": k}, **({"pending": True, "rid": pend[k]} if k in pend else {}))
                           for k, gs in rk if gs or k in pend]
        accounts.append(a)
    if pid == "codex":                      # measured weight check: tokens per 1 % against the weight-1 seats, over the sampled seats
        meas = measured_ratios((extra.get("codex") or {}).get("pairs") or {}, now)
        sug = weight_suggestions((extra.get("codex") or {}).get("pairs") or {}, now)
        for a in accounts:
            x, n, wide = meas.get(a["label"], (None, 0, {}))
            a["ratio"] = dict({"n": n}, **({"x": round(x, 2)} if x is not None else {}), **wide)
            if a["label"] in sug:
                a["suggest"] = {"w": sug[a["label"]][0], "n": sug[a["label"]][1]}
    dflt = {w: p for w, _, p in wins}
    ch = carry_good(hist, pid)                 # a failed read keeps the seat in the pool, as the headline (latest_of) already has it
    limits = [x for x in (build_limit(ch, latest, pid, wid, lbl, now, dflt) for wid, lbl in lims) if x]
    if pid == "muse" and not any(x["id"] == "s" for x in limits) and any(s.get("idle") for s in seats_of(latest, pid).values()):
        limits.insert(0, {"id": "s", "label": "5-hour", "idle": True, "cap": 100, "now": 0, "hist": [], "burn": {}, "drain": {}, "seats": []})      # idle Muse: a card with no value, never a made-up 0%
    out = {"id": pid, "name": name, "total": len(accounts), "loaded": sum(a["ok"] for a in accounts),
           "signed": sum(1 for a in accounts if a["ok"] or a["windows"] or a["email"]),        # what the tabs count: a placeholder row for a signed-out program (no reading, no address) is not an account
           "accounts": accounts, "limits": limits}
    if not out["signed"] and all(a.get("note") in {cap_note(n) for n in SIGNED_OUT_NOTES} for a in accounts):     # a row's note is already through cap_note
        out["signedOut"] = True     # no account at all, only a "not signed in" row: the page hides its tab (owner 2026-12-08: "hide tabs without any accounts (in my case Kimi)"); a reader that fails keeps its tab and note
    if use:
        out["inUse"] = use
    if ("cli" if pid == "claude" else "both") in sw:
        out["best"] = True                                 # the header's best/next seat button: its rotator is here
    if pid == "codex":
        out["canReset"] = bool(extra.get("canReset"))      # the redeem script exists: the page may offer Apply reset
    if pid == "claude" and extra.get("claudeReset"):
        out["canReset"] = True                             # claudeResetCredits is on: the page may offer the per-kind Apply buttons
    note = PROVIDER_NOTE.get(pid) or (extra.get("pnote") or {}).get(pid)
    if pid == "codex" and extra.get("codexRefresh") is False:     # known to be off (a build without the key says nothing)
        note = note + " " + CODEX_NO_REFRESH if note else CODEX_NO_REFRESH
    mixed = sorted({a["plan"] for a in accounts if a.get("plan") and "w" not in a})
    if len(mixed) > 1:                      # seats on different plans counted as equal: the pool is only meaningful once the user sizes them
        hint = "Seats are on different plans (%s) but count equally. Set planWeights or seatWeights in rotator.local.json." % ", ".join(mixed)
        note = note + " " + hint if note else hint
    if note:
        out["note"] = note
    return out


def build(hist, now, emails=None, app=False, extra=None):
    extra = extra or {}
    set_weights(extra.get("weights"))
    provs = [p for p in (build_provider(hist, pid, emails or {}, now, extra) for pid in PROVIDERS) if p]
    out = {"now": int(now), "app": app, "first": hist[0]["t"] if hist else None, "providers": provs}
    if extra.get("build"):
        out["build"], out["update"] = extra["build"], extra.get("update")       # the page reloads itself when `build` changes; `update` says what the banner shows
        if extra.get("serverBuild"):
            out["serverBuild"] = extra["serverBuild"]       # the server's own code only: Update now's wait reloads when this changes (a replaced page file changes `build` while the old server still answers)
            if "serverStale" in extra:
                out["serverStale"] = bool(extra["serverStale"])       # the server's files on disk differ from what it loaded: the page does not reload on a new `build` until the server has restarted
    d = extra.get("drift")
    if d and d.get("differing"):
        out["drift"] = {"n": len(d["differing"]), "names": [str(x) for x in d["differing"]], "checked": int(_f(d.get("checked")) or 0) or None}
    if isinstance(extra.get("pcacheError"), str) and extra["pcacheError"]:
        out["pcacheError"] = extra["pcacheError"]
    guard = extra.get("guardWarning")
    if isinstance(guard, str) and guard in GUARD_WARNINGS:
        out["guardWarning"] = GUARD_WARNINGS[guard]   # fixed copy only, even in a saved dashboard
    return out


BT_TARGETS = (("claude", "w", "Claude all models"), ("claude", "f", "Claude Fable"), ("codex", "w", "Codex weekly"))
BT_METHODS = ("typical", "3h", "24h")


def backtest(hist, targets=BT_TARGETS, every=6 * 3600, ahead=DAY, fresh=6 * 3600, minpts=8):
    """How well each rate method projects 24 h ahead: {target label: {"n": origins, method: mean absolute error in pooled % points}}.
    An origin is every 6 h grid point with at least 24 h of history behind it and `ahead` of recorded history after it. Each method projects
    from the state at the origin (the last record at most `fresh` s old; `minpts` recorded points needed after it) with quotaProject's rules (typical: the hour profile of the history before the origin only; 3h, 24h: that burn
    held flat); the error at an origin is the mean |projected - recorded| over the recorded points in the next `ahead`, divided by the pool's weight at
    the origin (remaining() and project() count a seat as its weight x 100 %, so the pool's cap is 100 x the weights) to give pooled % points of
    THIS pool, which is also what keeps a big pool from outweighing a small one in backtest_table's overall figure; the figure is the mean over origins."""
    out = {}
    for pid, wid, label in targets:
        cg = carry_good(hist, pid)
        rows = [h for h in cg if remaining(h, wid, pid=pid)[1]]      # origins and recorded points are real readings
        if len(rows) < 2:
            continue
        seq = [h for h in cg if seats_of(h, pid) and h["t"] >= rows[0]["t"]]     # burn and profile keep a failed-read gap as a break, from the first measurement on, as build_limit does
        sts = [h["t"] for h in seq]
        ts, dflt = [h["t"] for h in rows], {w: p for w, _, p in PROVIDERS[pid][1]}
        p, lefts = prep(seq, wid, pid), [remaining(h, wid, pid=pid)[0] for h in rows]
        errs = {m: [] for m in BT_METHODS}
        t0 = (ts[0] + DAY) // every * every + every
        while t0 + ahead <= ts[-1]:
            i = bisect.bisect_right(ts, t0) - 1
            actual = [(ts[j] - t0, lefts[j]) for j in range(i + 1, bisect.bisect_right(ts, t0 + ahead))]
            prof = hour_profile(seq[:bisect.bisect_right(sts, ts[i])], wid, pid) if t0 - ts[i] <= fresh else None
            rates = {"typical": prof and prof[0], "3h": burn_p(p, 3, t0), "24h": burn_p(p, 24, t0)}
            if len(actual) >= minpts and all(r is not None for r in rates.values()):
                seats = []
                for lab, s in seats_of(rows[i], pid).items():
                    u = util_at(s, wid, t0)
                    if u is not None:
                        per = s.get(wid + "p") or dflt[wid]
                        seats.append({"used": u, "reset": _roll(s.get(wid + "r"), per, t0), "period": per, "w": wt(pid, lab)[0]})
                cap = sum(s["w"] for s in seats)             # the pool's weight: its values run to 100 x cap
                for m, r in (rates.items() if cap > 0 else ()):
                    pts = project(seats, r, t0, ahead)[0]
                    errs[m].append(sum(abs(pts[round(dt / 600)][1] - v) for dt, v in actual) / len(actual) / cap)
            t0 += every
        if errs["typical"]:
            out[label] = dict({"n": len(errs["typical"]), "errs": errs}, **{m: sum(e) / len(e) for m, e in errs.items()})
    return out


def backtest_table(res):
    """Plain-text table of backtest(): per target and over all origins, then the method with the lowest overall error."""
    rows = [("Limit", "Origins") + BT_METHODS]
    allerr = {m: [] for m in BT_METHODS}
    for label, r in res.items():
        rows.append((label, str(r["n"])) + tuple("%.1f" % r[m] for m in BT_METHODS))
        for m in BT_METHODS:
            allerr[m] += r["errs"][m]
    if not allerr["typical"]:
        return "no limit has enough history to backtest", None
    mean = {m: sum(e) / len(e) for m, e in allerr.items()}
    best = min(BT_METHODS, key=lambda m: mean[m])
    rows.append(("All (per origin)", str(len(allerr["typical"]))) + tuple("%.1f" % mean[m] for m in BT_METHODS))
    w = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    lines = ["  ".join(c.ljust(w[i]) if i == 0 else c.rjust(w[i]) for i, c in enumerate(r)) for r in rows]
    return chr(10).join(lines + ["mean absolute error in pooled %% points over 24 h; lowest overall: %s" % best]), best


def seat_emails(root, fallback):
    """{label: email} for Claude: each seat folder's email.txt (trimmed), else the backfill map's. token.txt is never read."""
    out = dict(fallback)
    for d in glob.glob(os.path.join(root, "*", "email.txt")):
        try:
            with open(d, encoding="utf-8-sig") as fh:
                e = fh.read().strip()
        except OSError:
            continue
        if e:
            out[os.path.basename(os.path.dirname(d))] = e
    return out


def load_emails():
    """{provider: {label: email}}: Claude's from the seat folders (backfill map as fallback), the others from their own readers."""
    out = dict(load_pcache().get("emails") or {})
    try:
        with open(EMAILS, encoding="utf-8") as fh:
            fb = json.load(fh)
    except (OSError, ValueError):
        fb = {}
    out["claude"] = seat_emails(ROOT, fb if isinstance(fb, dict) else {})
    return out


# ---------------------------------------------------------------- storage and rendering

def pending_claims(c):
    """The provider cache's unsettled Claude claims as {"seat:kind": request id} (a claim under the older per-grant key is left out: it is re-keyed
    on its next click). The request id goes to the page so a resend names the claim it means; grant ids never do."""
    return {k: v.get("id") for k, v in (c.get("credits_claims") or {}).items() if isinstance(v, dict) and v.get("gid") and k.split(":", 1)[-1] in RESET_KINDS}


# app-subagent-guard.py:note_entrypoint names each marker with a readable prefix and the CRC of
# the exact value. All known values are short, lower-case ASCII. A case-only rename changes the CRC.
KNOWN_GUARD_MARKERS = frozenset("%s-%08x" % (v, zlib.crc32(v.encode("ascii"))) for v in
                                ("cli", "sdk-cli", "claude-vscode", "claude-desktop", "claude-desktop-3p", "local-agent", "local_agent"))
GUARD_WARNINGS = {
    "unknown": "App subagent guard: unfamiliar launcher recorded. Check the local entrypoint inventory for a renamed app.",
    "desktop": "App subagent guard: a CLI reported the desktop terminal. Check whether the app still runs the guard.",
    "both": "App subagent guard: unfamiliar launcher and desktop-marked CLI recorded. Check the local entrypoint inventory.",
    "unchecked": "App subagent guard: could not check the local entrypoint inventory. Review it manually.",
}


def guard_warning():
    """One advisory for the local inventory. Never open marker files, report their names, or read the deny log."""
    if not os.path.isabs(HOME):
        return None
    folder = os.path.join(HOME, ".claude-shared", "state", "app-subagent-guard", "entrypoints-seen")
    unknown = desktop = False
    try:
        with os.scandir(folder) as entries:
            for i, entry in enumerate(entries):
                if i >= 32:                    # even a directory full of unrelated files takes bounded work
                    return "unchecked"
                if entry.name in KNOWN_GUARD_MARKERS or not entry.is_file(follow_symlinks=False):
                    continue
                if entry.name == "desktop-cli.signal":
                    desktop = True
                elif re.fullmatch(r"[\w-]{1,40}-[0-9a-f]{8}", entry.name):
                    unknown = True
                if unknown and desktop:
                    return "both"
    except FileNotFoundError:                  # the guard need not be installed or have run yet
        return None
    except OSError:
        return "unchecked"
    return "unknown" if unknown else "desktop" if desktop else None


def load_extra():
    """What build() takes besides history and emails: provider cache notes, rotator drift and guard status."""
    drift, perr = None, None
    for n in range(3):
        try:
            c = load_pcache(strict=True)
            break
        except PcacheError as e:
            if isinstance(e.__cause__, OSError) and n < 2:
                time.sleep(0.2)             # an OSError may be one writer's moment (the file mid-replace): read again before the page is told anything
                continue
            c, perr = load_pcache(), str(e)         # bad content, or an OSError that stays: the page shows why, and holds back every button that would write it
            break
    plans, pairs = codex_measure()
    try:
        with open(os.path.join(STATE, ".rotator-drift.json"), encoding="utf-8-sig") as fh:
            drift = json.load(fh)
    except (OSError, ValueError):
        pass
    bid, stale = build_id(), server_stale()      # one snapshot: the page files first, then whether the server files still match what it loaded (a swap between the two reads can only make this say stale)
    return {"notes": c.get("notes"), "pnote": c.get("pnote"), "credits": c.get("credits") if credits_enabled() else None, "claims": pending_claims(c), "claudeReset": credits_enabled(), "drift": drift if isinstance(drift, dict) else None, "canReset": redeem_script() is not None, "inUse": in_use(), "switch": switch_targets(),
            "weights": dict(read_weights_cfg(), plans={"codex": plans}), "codex": {"pairs": pairs}, "guardWarning": guard_warning(),
            "codexPending": {s: (v.get("id") or "") if isinstance(v, dict) else "" for s, v in sorted((c.get("codex_pending") or {}).items())},
            "codexAwait": sorted(s for s, v in (c.get("codex_pending") or {}).items() if isinstance(v, dict) and v.get("await")), "codexRefresh": codex_usage_argv() is not None, "pcacheError": perr,
            "build": bid, "serverBuild": server_build_id(), "serverStale": stale, "update": {"auto": autoupdate_enabled(), "checkout": in_checkout(), "state": UPDATE["state"], "text": UPDATE["text"], "attempt": UPDATE["attempt"], "restart": UPDATE["restart"], "done": c.get("updated") if isinstance(c.get("updated"), dict) else None, "held": held_state(drift, c)}}


LOCK_WAIT = 30                      # s: how long a writer waits for the history or provider-cache lock
_SIG = None                         # HIST's (mtime, size) as this process last read or wrote it


def hist_sig():
    try:
        st = os.stat(HIST)
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None


def hist_lock(wait=LOCK_WAIT):
    """Cross-process lock on HIST (the app, the scheduled sample and --backfill all write it): every write holds it."""
    return file_lock(HIST + ".lock", wait)


def pcache_lock(wait=LOCK_WAIT):
    """Cross-process lock on PCACHE: every read-modify-write of the provider cache holds it (pcache_txn, sample)."""
    return file_lock(PCACHE + ".lock", wait)


@contextlib.contextmanager
def file_lock(path, wait=LOCK_WAIT):
    """A cross-process lock the OS holds for the open lock file (msvcrt.locking on Windows, fcntl.flock elsewhere): it is released when
    its owner exits, so a crash never leaves it held and there is no stale-lock guess. Two handles exclude each other, threads included.
    Waits up to `wait` s, then TimeoutError. The lock file itself stays."""
    fh = open(path, "a+b")
    try:
        end = time.time() + wait
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.time() >= end:
                    raise TimeoutError("lock held over %d s: %s" % (wait, path))
                time.sleep(0.1)
        try:
            yield
        finally:
            if os.name == "nt":
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


def finite(o):
    """o with every NaN/infinity removed (a dict drops the key, a list holds None): bare NaN is not JSON, and the page's JSON.parse rejects it.
    Applied wherever records are written or served, and to records read back, so a value no parser caught still cannot break the page."""
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if isinstance(o, dict):
        return {k: finite(v) for k, v in o.items() if not (isinstance(v, float) and not math.isfinite(v))}
    if isinstance(o, list):
        return [finite(v) for v in o]
    return o


def _read_hist():
    """(history oldest first with Cursor's retired key stripped in memory, whether any was stripped); notes the file's signature."""
    global _SIG
    sig, hist = hist_sig(), []      # stat first: a write during the read leaves the signature stale, so it is re-read later
    try:
        with open(HIST, encoding="utf-8") as fh:
            for line in fh:
                try:
                    hist.append(finite(json.loads(line)))
                except ValueError:
                    pass  # a torn last line from a run that was killed mid-write
    except OSError:
        pass
    old = [h for h in hist if "cursor" in h]
    for h in old:
        del h["cursor"]
    hist.sort(key=lambda h: h["t"])
    _SIG = sig
    return hist, bool(old)


def load():
    """The history, oldest first (imported points are appended out of order). Cursor's retired key is stripped, once, on disk too."""
    hist, old = _read_hist()
    if old:
        with hist_lock():
            hist = _read_hist()[0]      # again under the lock, so a line appended meanwhile is not dropped
            write_all(hist)
    return hist


def write_all(hist):
    """Replace HIST with hist; the caller holds hist_lock()."""
    global _SIG
    tmp = HIST + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.writelines(json.dumps(finite(h), separators=(",", ":")) + "\n" for h in hist)
    os.replace(tmp, HIST)
    _SIG = hist_sig()


def append_lines(recs):
    """Append recs to HIST; the caller holds hist_lock()."""
    global _SIG
    with open(HIST, "a", encoding="utf-8") as fh:
        fh.writelines(json.dumps(finite(r), separators=(",", ":")) + "\n" for r in recs)
    _SIG = hist_sig()


def save(hist, rec, now):
    """Append rec; once a day, rewrite the file without lines older than KEEP_DAYS. Under the lock, a file another
    process changed since this one last read or wrote it (a --backfill) is re-read first, and the prune always re-reads,
    so a rewrite never drops what someone else wrote. Returns the history in time order (an appended rec can sit after a newer line in the
    file; _read_hist sorts on every read)."""
    with hist_lock():
        if hist_sig() != _SIG:
            hist = _read_hist()[0]
        if hist and hist[0]["t"] < now - (KEEP_DAYS + 1) * 86400:
            keep = sorted([h for h in _read_hist()[0] if h["t"] >= now - KEEP_DAYS * 86400] + [rec], key=lambda h: h["t"])
            write_all(keep)
            return keep
        append_lines([rec])
    return sorted(hist + [rec], key=lambda h: h["t"])   # rec's t was taken before the slow provider reads: a sample another process saved meanwhile can be newer


def page_html(data):
    def read(name):
        try:
            with open(os.path.join(HERE, name), encoding="utf-8") as fh:
                return fh.read()
        except OSError:
            return ""
    blob = json.dumps(finite(data), separators=(",", ":")).replace("</", "<\\/")
    sim = read("usage-sim.js")
    tpl = read("usage-dashboard.template.html")
    if data.get("app"):
        # the desktop app window must not hard-reload itself: the browser schedules a meta refresh as the page loads, and removing the tag later
        # (the template script does that too) does not cancel it, so the tag is left out of the text the app is served
        tpl = re.sub(r'<meta http-equiv="refresh"[^>]*>\r?\n?', "", tpl)
    # one pass, so neither inserted text can be re-scanned for the other placeholder
    return re.sub(r"__DATA__|__SIM__", lambda m: blob if m.group() == "__DATA__" else sim, tpl)


def render(data):
    # a temp file of its own per render: the server and a one-shot --render can run at once, and sharing OUT + ".tmp" let one
    # truncate the page the other was about to os.replace into place
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(OUT) or ".", prefix=os.path.basename(OUT) + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(page_html(data))
        os.replace(tmp, OUT)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


# ---------------------------------------------------------------- codex history from session logs

CODEX_WIN = {10080: ("w", WEEK), 300: ("s", 18000)}     # window_minutes -> (window id, period s), as parse_codex does
SLOP = 120                                              # s: how far apart two resets_at may be and still be the same window


def rollout_files(cdir, now, since):
    """[(path, seat or None)]: rollout logs modified in the last KEEP_DAYS and after `since`. A home's log belongs to that seat; the active login's to None."""
    out = []
    for pat, home in ((os.path.join(cdir, "homes", "*", "sessions", "**", "rollout-*.jsonl"), True),
                      (os.path.join(cdir, "sessions", "**", "rollout-*.jsonl"), False)):
        for f in glob.glob(pat, recursive=True):
            try:
                mt = os.path.getmtime(f)
            except OSError:
                continue
            if mt >= now - KEEP_DAYS * DAY and mt > since:
                out.append((f, os.path.relpath(f, os.path.join(cdir, "homes")).split(os.sep)[0] if home else None))
    return out


IMPORT_RETRIES = 3        # consecutive failed imports before the watermark moves past them anyway


def rollout_events(path, strict=False):
    """(t, {window id: (used fraction, reset, period)}) for each usable token_count line, read streaming; bad lines are skipped.
    A file that cannot be opened or read is skipped too, unless `strict`: then an OSError other than FileNotFoundError (a file deleted since it was
    listed is gone for good) is raised, so an import cannot count a momentarily unreadable log as read and move its watermark past it."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"token_count"' not in line:
                    continue
                try:
                    j = json.loads(line)
                    p = j["payload"]
                    rl = p["rate_limits"] if p["type"] == "token_count" else None
                    t = _fromiso(j["timestamp"]).timestamp()
                    if not isinstance(rl, dict) or rl.get("limit_id") not in (None, "codex"):
                        continue        # another limit family (e.g. "premium") is not the plan's quota
                    wins = {}
                    for part in ("primary", "secondary"):
                        x = rl.get(part)
                        w = CODEX_WIN.get(int(_f(x.get("window_minutes")) or 0)) if isinstance(x, dict) else None
                        used, reset = (_f(x.get("used_percent")), _f(x.get("resets_at"))) if w else (None, None)
                        if used is not None and reset:
                            wins[w[0]] = (used / 100, int(reset), w[1])
                except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
                    continue            # one bad line (a non-finite number, deep nesting) is skipped, never the whole import
                if wins:
                    yield int(t), wins
    except OSError as e:
        if strict and not isinstance(e, FileNotFoundError):
            raise
        return


def codex_events(cdir, now, since, known, changed=None):
    """[(t, seat, wins)] oldest first. `known` {window id: {reset: {seats}}} is seeded from the labelled caches; each home's own events add to it,
    and an active-login event goes to the one seat whose known reset for that window is within SLOP s (no match, or several seats: skipped).
    `changed` {seat: time its change of account was first seen}: a reset the home's log shows from before that is the old account's, so it matches only events from before it too."""
    changed, own, act, before = changed or {}, [], [], {}
    for f, seat in rollout_files(cdir, now, since):
        (own if seat else act).extend((t, seat, w) for t, w in rollout_events(f, strict=True))
    for t, seat, wins in own:
        for w, (_, r, _) in wins.items():
            (before if t < changed.get(seat, 0) else known).setdefault(w, {}).setdefault(r, set()).add(seat)
    for t, _, wins in act:
        seats = {x for m in (known, before) for w, (_, r, _) in wins.items() for kr, ss in m.get(w, {}).items() if abs(kr - r) <= SLOP
                 for x in ss if m is known or t < changed[x]}
        if len(seats) == 1:
            own.append((t, seats.pop(), wins))
    return sorted((e for e in own if e[0] >= now - KEEP_DAYS * DAY), key=lambda e: e[0])


def rollout_records(events, taken, rebuilt, hist=(), carry=False):
    """History records from attributed events: one per 5 minutes, each carrying every seat seen so far at its newest state;
    none in a 5-minute bucket listed in `taken` (a recorded point is never overwritten). `rebuilt` flags them b like the Claude backfill.
    A seat's state starts from (and is refreshed by) the latest earlier `hist` record when that reading is newer, or is of a newer login ("lg") whatever its age, so a seat idle in the logs
    stays in records that build_limit reads as the whole pool, and a seat a sampled record does not list (removed from Codex) is dropped from it there. An event older than the seat's state (a record's measurement can be newer than
    the record's own time) is not applied to that seat; the other seats' events and the bucketing go on as usual.
    With `carry`, when the last event falls in a taken bucket (so no record holds it), one more record flagged "carry" is added with every
    seat's newest state: never saved (append_rollouts and take drop it), only for newest_codex, so the current sample still gets that reading."""
    prior = sorted((h for h in hist if isinstance(h.get("codex"), dict)), key=lambda h: h["t"])
    state, recs, i = {}, [], 0
    for t, seat, wins in events:
        while i < len(prior) and prior[i]["t"] <= t:
            if not prior[i].get("b"):       # a sampled record lists every seat that had a home then (an empty one: the last saved home removed), so a seat it lacks was removed and is not carried past it; a --backfill ("b") record lists only the seats the logs had shown, so it is exempt (records the sampler imports from the logs carry the whole replay state and are not flagged)
                for s in [s for s in state if s not in prior[i]["codex"]]:
                    del state[s]
            for s, v in prior[i]["codex"].items():
                old = state.get(s) or {}
                if isinstance(v, dict) and (v.get("lg") or 0, v.get("ts") or prior[i]["t"]) > (old.get("lg") or 0, old.get("ts", -1)):      # a newer login's reading wins over the account before it, however old
                    state[s] = dict(v, ts=v.get("ts") or prior[i]["t"])
            i += 1
        st = state.setdefault(seat, {})
        if (st.get("ts") or -1) <= t:                 # an earlier record's measurement newer than this event (a coalesced record carries one) is not replaced by the older event
            st.pop("ok", None); st.pop("note", None)  # an event is a real measurement: a note this seat inherited from an earlier record (ok False) is not carried onto it
            for w, (used, reset, period) in wins.items():
                st[w], st[w + "r"], st[w + "p"] = used, reset, period
            st["ts"] = t
        k = t // BUCKET5
        if k in taken:
            continue
        snap = {a: dict(b) for a, b in state.items()}
        if recs and recs[-1]["t"] // BUCKET5 == k:
            recs[-1]["codex"] = snap
        else:
            recs.append(dict({"t": t, "codex": snap}, **({"b": 1} if rebuilt else {})))
    if carry and events and events[-1][0] // BUCKET5 in taken:
        recs.append({"t": events[-1][0], "codex": {a: dict(b) for a, b in state.items()}, "carry": 1})
    return recs


CODEX_WINDOW_KEYS = ("w", "wr", "wp", "s", "sr", "sp", "ts")    # what a rollout log can measure; banked / bankedList come only from the cache


def one_shot(now):
    """Sample once and save (the run with no --serve). The history is loaded after the slow sample, and the sample's Codex seats keep the
    newest measurement in it (newest_codex). The compare is not made under the history lock, so a record written between this load and
    the save is not compared; at worst that is one older Codex point, which later samples' newest_codex corrects."""
    rec = sample(now)
    hist = load()
    return save(hist, newest_codex(rec, hist), now)


def newest_codex(rec, hist, new=()):
    """Each Codex seat in sample `rec` keeps the newest measurement (by its own ts) among this sample's cache reading, the rollout points just read
    (`new`) and every earlier record holding that seat: a cache value older than what the logs or an earlier sample already saw never wins,
    so it cannot mask a newer reading or fake a drop in burn. A seat whose sample carries no measurement (a note, no ts) takes the newest reading
    among `new` alone, never an earlier record's (a seat with no usage cached would otherwise show the last sample's old figures as current):
    its note and ok are dropped then, since a measurement is not a failed read (latest_of would swap a failed seat for an older good reading).
    With nothing in `new` for it, it is left as it is. The time of a home's last change of account ("lg") is also taken from the history when the
    provider cache has lost it (the file was deleted or cannot be read); this sample's cache reading, when from before that time, then gives way to the newest
    record saved under the same login, banked resets included, or to a "no usage cached yet" note when there is none. A reading of the account the home held before its last login (of_login) is never taken.
    Otherwise a newer record supplies only the usage-window fields (CODEX_WINDOW_KEYS): its banked / bankedList were copied forward from older
    records by rollout_records, and would overwrite the cache's fresher count of banked resets."""
    cur = rec.get("codex")
    if not isinstance(cur, dict):
        return rec
    raised = set()
    for h in hist:
        for seat, v in (h.get("codex") or {}).items():
            c = cur.get(seat)
            if isinstance(c, dict) and isinstance(v, dict) and (v.get("lg") or 0) > (c.get("lg") or 0):
                c["lg"] = v["lg"]
                raised.add(seat)

    def measured(v):                        # a real reading: rollout_records carries every seat forward, an earlier note too (stamped with a ts but no window)
        return isinstance(v, dict) and bool(v.get("ts")) and v.get("ok") is not False and (v.get("w") is not None or v.get("s") is not None)
    for seat in raised:                     # the change was not remembered when the cache was read, so one from before it is not trusted: the newest reading saved under this login counts instead
        c = cur[seat]
        if c.get("ts") and c["ts"] < c["lg"]:
            mine = [v for v in ((h.get("codex") or {}).get(seat) for h in hist) if measured(v) and of_login(v, c["lg"])]
            cur[seat] = dict(max(mine, key=lambda v: v["ts"]) if mine else {"ok": False, "note": "no usage cached yet"}, lg=c["lg"])
    best = {}
    for h in new:                           # only a measurement: rollout_records carries every seat forward, an earlier note too (stamped with a ts but no window)
        for seat, v in (h.get("codex") or {}).items():
            if measured(v) and of_login(v, (cur.get(seat) or {}).get("lg")) and v["ts"] > (best.get(seat) or {}).get("ts", 0):
                best[seat] = v
    for seat, v in best.items():
        c = cur.get(seat)
        if isinstance(c, dict) and not c.get("ts"):
            cur[seat] = dict({k: x for k, x in c.items() if k not in CODEX_WINDOW_KEYS + ("ok", "note")}, **{k: x for k, x in v.items() if k in CODEX_WINDOW_KEYS})
    for h in list(new) + list(hist):        # every record, not the first one met: an older record can hold a newer measurement
        for seat, v in (h.get("codex") or {}).items():
            c = cur.get(seat)
            if isinstance(c, dict) and measured(v) and of_login(v, c.get("lg")) and c.get("ts") and v["ts"] > c["ts"]:      # a carried note, however new its ts, never replaces a reading
                cur[seat] = dict({k: x for k, x in c.items() if k not in CODEX_WINDOW_KEYS}, **{k: x for k, x in v.items() if k in CODEX_WINDOW_KEYS})
    return rec


def import_rollouts(hist, now, rebuilt, since=0, cdir=None, carry=False, changed=None):
    """-> (new records, {seat: (events, earliest t)}) from the Codex rollout logs; buckets `hist` already has a codex point in are left alone.
    `changed`: {seat: time} of the last change of account of each seat in this tick's sample, including one `hist` does not hold yet."""
    sink, known = [], {}
    read_codex(cdir, sink)      # before cdir gets its default: only the real folder goes with the provider cache's logins
    cdir = cdir or os.path.join(HOME, ".codex")
    for label, c in sink:
        seat = parse_codex(c)
        for w in "sw":
            if seat and seat.get(w + "r"):
                known.setdefault(w, {}).setdefault(int(seat[w + "r"]), set()).add(label)
    changed = dict(changed or {})
    for h in hist:
        for seat, v in (h.get("codex") or {}).items():
            if isinstance(v, dict) and v.get("lg"):
                changed[seat] = max(changed.get(seat, 0), v["lg"])
    ev = codex_events(cdir, now, since, known, changed)
    per = {}
    for t, seat, _ in ev:
        n, first = per.get(seat, (0, t))
        per[seat] = (n + 1, min(first, t))
    return rollout_records(ev, {h["t"] // BUCKET5 for h in hist if "codex" in h}, rebuilt, hist, carry), per


_ROLL = {}      # rollout path -> ((mtime, size), parsed events): a log is parsed again only when it changed


def rollout_tokens(path):
    """[(t, plan_type or None, weekly used %, weekly reset, tokens so far or None)] for each usable token_count line of one rollout log.
    Tokens are input minus cached input plus output (total_token_usage is cumulative over the session), so cached input, which costs next to nothing, does not count."""
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"token_count"' not in line:
                    continue
                try:
                    j = json.loads(line)
                    p = j["payload"]
                    rl = p["rate_limits"] if p["type"] == "token_count" else None
                    t = _fromiso(j["timestamp"]).timestamp()
                except (ValueError, KeyError, TypeError, RecursionError):
                    continue
                if not isinstance(rl, dict) or rl.get("limit_id") not in (None, "codex"):
                    continue
                used = reset = tok = None
                for part in ("primary", "secondary"):
                    x = rl.get(part)
                    if isinstance(x, dict) and int(_f(x.get("window_minutes")) or 0) == 10080:
                        used, reset = _f(x.get("used_percent")), _f(x.get("resets_at"))
                info = p.get("info")
                u = info.get("total_token_usage") if isinstance(info, dict) else None
                if isinstance(u, dict) and _f(u.get("input_tokens")) is not None and _f(u.get("output_tokens")) is not None:
                    tok = _f(u["input_tokens"]) - (_f(u.get("cached_input_tokens")) or 0) + _f(u["output_tokens"])
                out.append((int(t), rl["plan_type"] if isinstance(rl.get("plan_type"), str) else None, used, reset, tok))
    except OSError:
        pass
    return out


def rollout_cached(path):
    try:
        st = os.stat(path)
    except OSError:
        return []
    key = (st.st_mtime, st.st_size)
    if path not in _ROLL or _ROLL[path][0] != key:
        _ROLL[path] = (key, rollout_tokens(path))
    return _ROLL[path][1]


def token_pairs(events):
    """[(t, tokens per 1 %)] from one log's events: from an anchor event to the next one whose weekly used % is at least 1 higher in the same window
    (resets within SLOP s of each other); that event becomes the anchor. Whole-percent readings tick only now and then, so the tokens between two ticks,
    not between two adjacent events, are what a percent costs. A new window or a token counter that went back starts over."""
    out, a = [], None
    for t, _, used, reset, tok in events:
        if used is None or reset is None or tok is None:
            continue
        if a is None or abs(reset - a[3]) > SLOP or used < a[1] or tok < a[2]:
            a = (t, used, tok, reset)
        elif used - a[1] >= 1:
            if tok > a[2]:
                out.append((t, (tok - a[2]) / (used - a[1])))
            a = (t, used, tok, reset)
    return out


def merged_events(chunks):
    """[(t, None, weekly used %, weekly reset, tokens so far)] for ONE seat from all its chunks (each a list of one log's, or one active-login run's, events).
    A weekly % is one meter per seat, but a seat often runs several Codex sessions at once, each with its own cumulative token counter: measured per log, a log's
    tokens between two ticks are only its share of what moved the meter. So each event contributes the tokens its own log added since that log's previous event (0 for a
    log's first event and when its counter goes back), the events of every chunk are put in time order, and the tokens are summed across them. Weekly used is the running
    maximum within a window (a log that lags behind another reads lower), and an event of a window older than the newest seen is dropped. token_pairs then runs on that."""
    ev = []
    for c in chunks:
        prev = None
        for t, _, used, reset, tok in c:
            if tok is None:
                continue
            ev.append((t, used, reset, 0 if prev is None or tok < prev else tok - prev))
            prev = tok
    out, cum, win, top = [], 0, None, 0
    for t, used, reset, d in sorted(ev, key=lambda e: e[0]):
        cum += d
        if used is None or reset is None:
            continue
        if win is None or reset > win + SLOP:
            win, top = reset, 0
        elif reset < win - SLOP:
            continue
        top = max(top, used)
        out.append((t, None, top, win, cum))
    return out


def measured_ratios(pairs, now, days=21, minn=5):
    """{seat: (ratio or None, samples, info)} from codex_measure's pairs: a seat's median tokens per 1 % over the last `days` days, divided by that figure for
    the smallest weight-1 seat that has one (the unit the weights count in). With fewer than `minn` pairs in the window (a rarely used seat) it falls back to ALL the seat's current-plan pairs, and info says
    so ({"wide": True, "from": oldest t, "to": newest t}) so the page can show how old they are; fewer than `minn` pairs altogether: no ratio.
    A sanity check on the configured weights, not an input to them."""
    recent, med, base = _measured(pairs, now, days, minn, True)
    out = {}
    for s, v in recent.items():
        wide = bool(v) and sum(t >= now - days * DAY for t, _ in pairs[s]) < minn
        out[s] = (med[s] / base if s in med and base else None, len(v), {"wide": True, "from": min(t for t, _ in v), "to": max(t for t, _ in v)} if wide and s in med and base else {})
    return out


def _measured(pairs, now, days, minn, wide=False):
    """(recent {seat: [(t, tokens per 1 %)]}, median {seat: tokens per 1 %} of the seats with `minn`, reference: the tokens per 1 % of the smallest weight-1 seat among them, or None).
    `wide`: a seat with fewer than `minn` pairs in the last `days` days is measured on all of its pairs instead."""
    recent = {s: [(t, v) for t, v in p if t >= now - days * DAY] for s, p in pairs.items()}
    if wide:
        recent = {s: r if len(r) >= minn else list(pairs[s]) for s, r in recent.items()}
    med = {s: statistics.median(v for _, v in r) for s, r in recent.items() if len(r) >= minn}
    ref = [m for s, m in med.items() if wt("codex", s)[0] == 1]
    return recent, med, min(ref) if ref else None     # the smallest weight-1 seat is the unit the weights count in; a median would let a bigger seat left at 1 by mistake drag it up


def nice_weight(x):
    """A measured ratio as a weight worth typing: the nearest 0.5 below 3 (never 0, which would drop the seat), a whole number from 3 up."""
    return math.floor(x + .5) if x >= 3 else max(0.5, math.floor(x * 2 + .5) / 2)


def weight_suggestions(pairs, now, days=21, minn=20, steady=1.25, off=1.3):
    """{seat: (suggested weight, samples)} for the Codex seats whose measured ratio deserves a different weight: at least `minn` samples in the last `days` days, the
    older and the newer half of them (by time) each within `steady` of the other against the same reference, and the ratio more than `off` away from the seat's current
    weight once rounded by nice_weight to something else. A suggestion only: nothing applies it."""
    recent, med, base = _measured(pairs, now, days, 5)
    out = {}
    for s, r in recent.items():
        if not base or len(r) < minn:
            continue
        v = [x for _, x in sorted(r)]
        old, new = (statistics.median(h) / base for h in (v[:len(v) // 2], v[len(v) // 2:]))
        w, x = wt("codex", s)[0], med[s] / base
        if max(old, new) / min(old, new) <= steady and w > 0 and max(x / w, w / x) > off and nice_weight(x) != w:
            out[s] = (nice_weight(x), len(r))
    return out


def seat_runs(events, known):
    """[(seat, [events])]: one active-login log's events cut into runs of CONSECUTIVE events of the same seat. An event is a seat's when exactly one seat in
    `known` ({weekly reset: {seats}}) has its reset within SLOP s of the event's own. An event of another seat, or of no seat or several (unattributable, in no
    run), ends the current run. The token counter is cumulative over the whole session, so tokens must never be measured across a switch of seats."""
    runs, cur = [], None
    for e in events:
        ss = {s for kr, x in known.items() if e[3] and abs(kr - e[3]) <= SLOP for s in x}
        if len(ss) != 1:
            cur = None
            continue
        seat = next(iter(ss))
        if cur is None or cur[0] != seat:
            cur = (seat, [])
            runs.append(cur)
        cur[1].append(e)
    return runs


def codex_measure(cdir=None, now=None):
    """({seat: plan_type}, {seat: [(t, tokens per 1 % of weekly use)]}) from the rollout logs. A home's log belongs to that seat; an active-login event to the one
    seat whose known weekly reset (the caches', and the homes' events') is within SLOP s of its own (none or several: skipped), as codex_events does (but with no regard to a change of account: issue #133). An active-login
    log is measured one run at a time (seat_runs): the session's token counter keeps counting across a switch of seats, so a run ends at an event of another seat or
    of none, and a seat's pairs never span another seat's tokens (A, then B, then A is two A runs, each with its own anchor). The plan is the newest event's plan_type."""
    known, sink = {}, []
    read_codex(cdir, sink)      # before cdir gets its default, as in import_rollouts
    cdir, now = cdir or os.path.join(HOME, ".codex"), now or time.time()
    files = rollout_files(cdir, now, 0)
    for label, c in sink:
        seat = parse_codex(c)
        if seat and seat.get("wr"):
            known.setdefault(int(seat["wr"]), set()).add(label)
    chunks = [(seat, rollout_cached(f)) for f, seat in files if seat]
    for seat, ev in chunks:
        for e in ev:
            if e[3]:
                known.setdefault(int(e[3]), set()).add(seat)
    for f, seat in files:
        if not seat:
            chunks += seat_runs(rollout_cached(f), known)
    plans, newest, by = {}, {}, {}
    for seat, ev in chunks:
        for t, plan, *_ in ev:
            if plan and t >= newest.get(seat, 0):
                plans[seat], newest[seat] = plan, t
    for seat, ev in chunks:             # only the seat's current plan is measured: an older plan's tokens per 1 % are another figure
        by.setdefault(seat, []).append([e for e in ev if e[1] == plans.get(seat)])
    return plans, {seat: token_pairs(merged_events(cs)) for seat, cs in by.items()}


# ---------------------------------------------------------------- backfill from .rotate-log.txt

LOG_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\s+(.*)$")
LOG_EMAIL = re.compile(r"-> ([A-Za-z]+) \(([^)\s]+@[^)\s]+)\)")      # a seat label is letters of any length (SEAT_RE), not one character


def _pct(m, i=1):
    return min(max(int(m.group(i)), 0), 100) / 100


def parse_log_line(msg):
    """-> {label: {"w": x, "f": y}} (fractions, only the keys this line carries)."""
    m = re.match(r"ROTATED '[A-Za-z]+' -> ([A-Za-z]+) \(.*?\) session \d+%, weekly (\d+)%(?:, fable (\d+)%)?", msg)
    if m:
        v = {"w": _pct(m, 2)}
        if m.group(3) is not None:
            v["f"] = _pct(m, 3)
        return {m.group(1): v}
    if msg.startswith("NO USABLE TARGET"):
        return {lab: {"w": min(int(w), 100) / 100} for lab, w in re.findall(r"\b([A-Za-z]+)=s(?:\d+%|n/a)/w(\d+)%", msg)}
    m = re.match(r"TRIGGER: active account '([A-Za-z]+)'", msg)
    if m:
        v = {}
        c = re.search(r"(FABLE|WEEKLY) window CAPPED at (\d+)%", msg)
        if c:
            v["f" if c.group(1) == "FABLE" else "w"] = _pct(c, 2)
        elif "FABLE window REJECTED" in msg:   # only a measured Fable %: a status-only rejection is no sample
            c = re.search(r"\bfable (\d+)%", msg)
            if c:
                v["f"] = _pct(c)
        c = re.search(r"\bweekly (\d+)%", msg)
        if c:
            v["w"] = _pct(c)
        return {m.group(1): v} if v else {}
    return {}


def backfill_records(log_text, latest_seats, start, end):
    """-> (records, {label: email}). Records cover [start, end) and carry each label's weekly (w) and Fable (f)
    value forward until its reset grid says it went back to 0."""
    grids = {(lab, k): s[k + "r"] for lab, s in latest_seats.items() for k in ("w", "f") if _f(s.get(k + "r"))}
    events, emails = [], {}
    for line in log_text.splitlines():
        m = LOG_LINE.match(line)
        if not m:
            continue
        t = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
        e = LOG_EMAIL.search(m.group(2))
        if e and e.group(1) in latest_seats and re.match(r"(ROTATED|DRY RUN)", m.group(2)):
            emails[e.group(1)] = e.group(2)        # the log is chronological, so the newest wins
        if start <= t < end:
            vals = {lab: v for lab, v in parse_log_line(m.group(2)).items() if lab in latest_seats}
            if vals:
                events.append((int(t), vals))

    def nxt(lab, k, t):
        r = grids.get((lab, k))
        return None if r is None else r - ((r - t - 1) // WEEK) * WEEK      # the first grid reset after t

    state, recs = {}, []
    for t, vals in sorted(events, key=lambda e: e[0]):
        for lab, v in vals.items():
            for k, x in v.items():
                if (lab, k) in grids:
                    state[(lab, k)] = (x, nxt(lab, k, t))
        seats = {}
        for (lab, k), (x, rst) in state.items():
            seats.setdefault(lab, {}).update({k: x if t < rst else 0.0, k + "r": nxt(lab, k, t)})
        rec = {"t": t, "s": seats, "b": 1}
        if recs and t - recs[-1]["t"] < 300:
            recs[-1]["s"] = seats                   # at most one record per 5 minutes
        else:
            recs.append(rec)
    return recs, emails


def when(t):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t))


def backfill_claude(real, days, now):
    """Rebuilt Claude records from the rotate log (None when it cannot run), written emails included."""
    seated = [h for h in real if "s" in h]
    if not seated:
        say("backfill: no real Claude history yet, nothing to anchor the reset grid to")
        return None
    try:
        with open(os.path.join(ROOT, ".rotate-log.txt"), encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as e:
        say("backfill: cannot read the rotate log (%s)" % type(e).__name__)
        return None
    recs, emails = backfill_records(text, seated[-1]["s"], now - days * 86400, seated[0]["t"])
    if emails:
        with open(EMAILS + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(emails, fh)
        os.replace(EMAILS + ".tmp", EMAILS)
    labels = sorted({lab for r in recs for lab in r["s"]})
    say("backfill: claude %d records (labels %s, %s), %d emails" % (len(recs), ",".join(labels) or "-",
                                                                   "%s .. %s" % (when(recs[0]["t"]), when(recs[-1]["t"])) if recs else "none", len(emails)))
    return recs


def backfill(days):
    """Rebuild past history (flagged b): Claude from the rotate log, Codex from the session logs. Recorded points are never touched."""
    hist = _read_hist()[0]              # the slow part runs unlocked; the lock covers only re-read -> merge -> write
    real, now = [h for h in hist if not h.get("b")], time.time()
    claude = backfill_claude(real, days, now)
    codex, per = import_rollouts(real, now, True)
    with hist_lock():
        hist = _read_hist()[0]          # again: a line the running app appended meanwhile is kept
        if claude is None:                  # keep what an earlier backfill rebuilt
            claude = [h for h in hist if h.get("b") and "s" in h]
        write_all(sorted([h for h in hist if not h.get("b")] + claude + codex, key=lambda h: h["t"]))
    say("backfill: codex %d records, %s" % (len(codex), "; ".join("%s %d events from %s" % (k, n, when(f)) for k, (n, f) in sorted(per.items())) or "no events"))


# ---------------------------------------------------------------- local app

def applog(msg):
    try:
        os.makedirs(STATE, exist_ok=True)
        with open(APPLOG, "a", encoding="utf-8") as fh:
            fh.write("%s  %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
        if os.path.getsize(APPLOG) > 200_000:
            with open(APPLOG, "rb") as fh:
                data = fh.read()
            data = data[len(data) // 2:]
            with open(APPLOG, "wb") as fh:
                fh.write(data[data.find(b"\n") + 1:])
    except OSError:
        pass


def host_ok(host, port):
    """DNS-rebinding guard: only the literal loopback names on our own port."""
    return (host or "").lower() in ("127.0.0.1:%d" % port, "localhost:%d" % port)


def manifest():
    return {"name": "Agent Dashboard", "short_name": "Agent Dashboard", "id": "/", "start_url": "/dashboard", "display": "standalone",
            "background_color": "#0c0a09", "theme_color": "#0c0a09",
            "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                      {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
                      {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}]}


RESET_TIMEOUT = 90


def redeem_script(cfg=None):
    """The Codex redeem script's path: `codexRedeemScript` in rotator.local.json (next to this script); None when unset or the file is
    missing, and then the page offers no Codex Apply reset. There is no default: a redeem helper is not part of this repo."""
    try:
        with open(cfg or os.path.join(HERE, "rotator.local.json"), encoding="utf-8-sig") as fh:
            p = json.load(fh).get("codexRedeemScript")
    except (OSError, ValueError, AttributeError):
        p = None
    if not isinstance(p, str) or not p:
        return None
    p = os.path.expanduser(p)
    return p if os.path.isfile(p) else None


CODEX_NO_REFRESH = ("Refresh does not update Codex: its numbers come from each seat's own Codex runs. To have Refresh read every Codex seat, set "
                    "codexUsageScript (and codexUsageArgs) in rotator.local.json to your Codex usage command; see the README.")
CODEX_STILL = "Codex is still updating; the page will catch up when it finishes."


def codex_usage_argv(cfg=None):
    """The command Refresh runs to update the Codex seats' usage caches before re-reading them: `codexUsageScript` (a path; a .ps1 runs under
    pwsh, a .py under py -3, anything else as is) and `codexUsageArgs` (a list of strings) in rotator.local.json. None when unset or missing:
    there is no default, every install's Codex tooling differs."""
    try:
        with open(cfg or os.path.join(HERE, "rotator.local.json"), encoding="utf-8-sig") as fh:
            c = json.load(fh)
        p, args = c.get("codexUsageScript"), c.get("codexUsageArgs") or []
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(p, str) or not p or not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        return None
    p = os.path.expanduser(p)
    if not os.path.isfile(p):
        return None
    ext = os.path.splitext(p)[1].lower()
    return (["pwsh", "-NoProfile", "-NonInteractive", "-File", p] if ext == ".ps1" else PY + [p] if ext == ".py" else [p]) + args


def run_codex_usage(argv, popen=subprocess.Popen):
    """Start the Codex usage command with no window at CHILD_FLAGS priority (Below Normal under --serve) and wait up to SWITCH_TIMEOUT s -> (error text or None, the process if still running).
    A non-zero exit is an error too: the command did not update the caches, so Refresh must not report Codex as updated.
    It is never killed: one still running is handed back, and the caller waits for it."""
    try:
        p = popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=CHILD_FLAGS)
    except (OSError, subprocess.SubprocessError) as e:
        return "The Codex usage command could not run: %s." % type(e).__name__, None
    try:
        rc = p.wait(timeout=SWITCH_TIMEOUT)
        return (None if rc == 0 else "The Codex usage command failed (exit %s); Codex was not updated." % rc), None
    except subprocess.TimeoutExpired:
        return None, p


def codex_homes(cdir=None):
    """The Codex seat labels: the folder names under ~/.codex/homes."""
    return sorted(os.path.basename(d) for d in glob.glob(os.path.join(cdir or os.path.join(HOME, ".codex"), "homes", "*")) if os.path.isdir(d))


def valid_seat(seat, homes):
    """A seat the reset may be applied to: letters only, and one of the Codex homes (exact match)."""
    return isinstance(seat, str) and re.fullmatch(r"[A-Za-z]+", seat) is not None and seat in homes


def valid_claude_seat(seat, seats):
    """A Claude seat the reset may be applied to: any folder under ROOT holding token.txt (token_seats), so letters, digits, "_" and "-" (the characters
    app-login-token.ps1 accepts for a seat name, which also caps it at 32: a longer label gets no app login and falls back to token.txt; no dot, slash or space, so the label is safe in a path and a command line), and one of `seats` (exact match)."""
    return isinstance(seat, str) and re.fullmatch(r"[A-Za-z0-9_-]+", seat) is not None and seat in seats


def codex_seat_from_read(rl, now):
    """The redeem script's read-only `rate_limits_before` -> a codex seat dict, or None. Like the Codex rotator, with no window durations the
    secondary slot is the weekly window and the primary the 5-hour one; a lone primary is the weekly."""
    def slot(k):
        w = rl.get(k) if isinstance(rl, dict) else None
        return w if isinstance(w, dict) and w.get("used_percent") is not None else None     # null = no such window (the script fills an absent one with nulls); a bad value (NaN) still holds its place
    p, s = slot("primary"), slot("secondary")
    weekly, session = (s, p) if s else (p, None)
    seat = {"ts": int(now)}
    for wid, w, per in (("w", weekly, WEEK), ("s", session, 18000)):
        if w and _f(w["used_percent"]) is not None:
            seat[wid], seat[wid + "r"], seat[wid + "p"] = _f(w["used_percent"]) / 100, _f(w.get("resets_at")), per
    if len(seat) == 1:
        return None
    n = _f(rl.get("banked_reset_credits"))
    if n is not None and n >= 0:
        seat["banked"] = int(n)
        seat["bankedList"] = sorted(({"title": str(x.get("title") or "Reset"), "expiresAt": int(e)} for x in rl.get("banked_reset_details") or []
                                     if isinstance(x, dict) and (e := _f(x.get("expires_at"))) is not None), key=lambda x: x["expiresAt"])
    return seat


def reset_result(seat, rep):
    """The redeem script's JSON report -> {"outcome": redeemed|alreadyRedeemed|nothingToReset|noCredit|error, "text"}; nothing from the report but its status, outcome and a trimmed error."""
    rep = rep if isinstance(rep, dict) else {}
    st, oc = rep.get("status"), rep.get("outcome")
    if st == "no_credit":
        return {"outcome": "noCredit", "text": "Seat %s has no banked reset to apply." % seat}
    if st == "redeemed":
        key = re.sub(r"[^a-z]", "", oc.lower()) if isinstance(oc, str) else ""
        o = {"alreadyredeemed": "alreadyRedeemed", "nothingtoreset": "nothingToReset"}.get(key, "redeemed")
        return {"outcome": o, "text": {"redeemed": "Reset applied to seat %s." % seat, "alreadyRedeemed": "That reset was already applied; nothing more was used.",
                                       "nothingToReset": "Seat %s had nothing to reset right now." % seat}[o]}
    err = re.sub(r"[A-Za-z0-9_\-.]{40,}", "[redacted]", re.sub(r"\s+", " ", str(rep.get("error") or "")))[:160]
    return {"outcome": "error", "text": "The reset did not go through" + (": " + err if err else ".")}


def run_reset(seat, script, popen=subprocess.Popen):
    """Apply one banked reset on `seat` (the script's --confirm), then read the seat again (its read-only mode): (result for the page, settled, new seat reading
    or None). `settled` only for a clear answer, the script's `redeemed` or `no_credit` report, or a script that could not start: anything else (a crash,
    unreadable output, its own error report) may have spent the credit, and the script mints a new claim each run, so the caller must not offer a retry.
    Both calls have no window and are NEVER killed: the script copies refreshed credentials back as it ends, so a kill could leave them stale (Store.codex_reset
    runs this off the request thread). Neither the script's stderr nor any token is kept."""
    def call(*extra):
        p = popen(PY + [script, "--account", seat] + list(extra), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                  creationflags=CHILD_FLAGS)
        try:
            out = p.communicate()[0] or b""
        except Exception as e:   # shortcut: started but lost: as unclear as a crash
            return {"status": "error", "error": "lost track of the script: %s" % type(e).__name__}
        try:
            return json.loads(out.decode("utf-8", "replace"))
        except ValueError:
            return {"status": "error", "error": "unreadable output (exit %s)" % p.returncode}
    try:
        rep = call("--confirm")
    except (OSError, subprocess.SubprocessError) as e:      # it never started: nothing was spent
        return {"outcome": "error", "text": "The reset did not go through: %s." % type(e).__name__}, True, None
    res, settled = reset_result(seat, rep), isinstance(rep, dict) and rep.get("status") in ("redeemed", "no_credit")
    if not settled:
        res = {"outcome": "error", "text": "The reset on seat %s is unconfirmed (%s). Apply reset stays off for that seat: check codex-usage, and if the reset "
                                           "was not used, use Clear, then apply again." % (seat, res["text"].split(": ", 1)[-1].rstrip("."))}
    try:
        rd = call()
    except (OSError, subprocess.SubprocessError):
        return res, settled, None
    return res, settled, (codex_seat_from_read(rd.get("rate_limits_before"), math.ceil(time.time())) if isinstance(rd, dict) and rd.get("status") == "checked" else None)


SWITCH_TIMEOUT = 120                                     # s: the Codex usage command, and every rotator call but a Claude app --relaunch
ROTATOR_TIMEOUT = 510                                    # s: a Claude app --relaunch closes the app (about 60 + 150 s, plus 5 s per window asked, for its own quit: ~210 s), waits up to 90 s for the seat lock, runs the sidebar stage (up to 60 s), switches and reopens it (up to 60 s of open retries): 420 s, plus ~90 s of headroom for the copies, the history sync and Python start-up
SWITCH_ROLES = {"claude": ("cli", "app", "best"), "codex": ("both", "best")}     # what /api/switch accepts; Codex's CLI and app share one login
SEAT_RE = re.compile(r"[A-Za-z]+")
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
EMAIL_RE = re.compile(r"[^\s@()<>\"',;]+@[^\s@()<>\"',;]+\.[A-Za-z]{2,}")


def switch_targets(here=None, cli_root=None, app_root=None, codex_dir=None):
    """{provider: {role: [seats]}}: the seats each rotator can switch to (letters-only names): Claude CLI seats with a token.txt, Claude app seats with a
    captured config.json, Codex homes with a saved auth.json. A role is left out when its rotator script is not next to this one."""
    here = here or HERE

    def seats(d, need):
        return sorted(os.path.basename(x) for x in glob.glob(os.path.join(d, "*")) if SEAT_RE.fullmatch(os.path.basename(x)) and os.path.isfile(os.path.join(x, need)))
    out, cl = {}, {}
    if os.path.isfile(os.path.join(here, "claude-cli-account.ps1")):
        cl["cli"] = seats(cli_root or ROOT, "token.txt")
    if os.path.isfile(os.path.join(here, "claude-app-rotator.ps1")):
        cl["app"] = seats(app_root or os.path.join(HOME, ".claude-app-seats"), "config.json")
    if cl:
        out["claude"] = cl
    if os.path.isfile(os.path.join(here, "codex-app-rotator.ps1")):
        out["codex"] = {"both": seats(os.path.join(codex_dir or os.path.join(HOME, ".codex"), "homes"), "auth.json")}
    return out


def switch_check(body, targets):
    """(provider, role, seat) for a valid /api/switch body, else None. The provider and role must be known and their rotator present; the seat must be
    letters only and one that rotator can use. "best" takes no seat (the rotator picks)."""
    if not isinstance(body, dict):
        return None
    p, r, s = body.get("provider"), body.get("role"), body.get("seat")
    if not isinstance(p, str) or not isinstance(r, str) or r not in SWITCH_ROLES.get(p, ()):
        return None
    t = targets.get(p) or {}
    if r == "best":
        return (p, r, None) if ("cli" if p == "claude" else "both") in t else None
    if not isinstance(s, str) or not SEAT_RE.fullmatch(s) or s not in t.get(r, ()):
        return None
    return p, r, s


def switch_argv(provider, role, seat, here=None):
    """The rotator call for one dashboard action, as an argv list (no shell). Claude's "best" is `--switch best` (`--best` only prints the ranking);
    `--no-usage` leaves the switch result as the CLI rotator's last line. Codex's "best" is the rotator's --rotate."""
    def ps(name, *a):
        return ["pwsh", "-NoProfile", "-File", os.path.join(here or HERE, name)] + list(a)
    if provider == "claude":
        if role == "app":
            return ps("claude-app-rotator.ps1", "--switch", seat, "--relaunch")
        return ps("claude-cli-account.ps1", "--switch", "best" if role == "best" else seat, "--no-usage")
    return ps("codex-app-rotator.ps1", "--rotate") if role == "best" else ps("codex-app-rotator.ps1", "--switch", seat)


def switch_outcome(rc, out):
    """{"outcome": ok|error, "text"}: the exit code and the rotator's last meaningful line (the last unindented one), without colour codes, tokens or
    email addresses."""
    lines = [x for x in (ANSI.sub("", y).rstrip() for y in (out or "").splitlines()) if x.strip()]
    last = next((x for x in reversed(lines) if not x[:1].isspace()), lines[-1] if lines else "").strip()
    t = re.sub(r"sk-ant-[A-Za-z0-9_\-]+", "[redacted]", last)
    t = re.sub(r"(?i)bearer\s+\S+", "Bearer [redacted]", t)
    t = re.sub(r"[A-Za-z0-9_\-.+/=]{40,}", "[redacted]", t)
    t = re.sub(r"\s+", " ", EMAIL_RE.sub("[email]", t))[:200]
    head = "Done" if rc == 0 else "Failed (exit %s)" % rc
    return {"outcome": "ok" if rc == 0 else "error", "text": head + (": " + t if t else ".")}


SWITCH_RUNNING = "Still switching; the dashboard will update when it finishes."
RESET_RUNNING = "Still applying the reset; the dashboard will update when it finishes."


def switch_result(p, outs):
    """switch_outcome() for a finished rotator process and its (stdout, stderr); stderr only when stdout said nothing."""
    out = (outs[0] or b"").decode("utf-8", "replace")
    return switch_outcome(p.returncode, out if out.strip() else (outs[1] or b"").decode("utf-8", "replace"))


def switch_timeout(argv):
    """How long the page waits for this rotator call: ROTATOR_TIMEOUT for a Claude app --relaunch (it can wait about 60 + 150 s, plus 5 s per window asked, for the app to quit, and up to 90 s for the seat lock, 60 s for the stage and 60 s of open retries), else
    SWITCH_TIMEOUT, so a stalled Codex or CLI switch hands over to the background waiter as soon as before."""
    return ROTATOR_TIMEOUT if "--relaunch" in argv else SWITCH_TIMEOUT


def run_switch(argv, popen=subprocess.Popen):
    """Start one rotator call with no window and wait up to switch_timeout(argv) s -> (switch_result(), None). A rotator still running then is NEVER killed (a kill
    mid-switch can leave a login moved aside but not replaced): -> ({"outcome": "running", ...}, the process), and the caller waits for it."""
    try:
        p = popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=CHILD_FLAGS)
    except (OSError, subprocess.SubprocessError) as e:
        return {"outcome": "error", "text": "The rotator could not run: %s." % type(e).__name__}, None
    try:
        return switch_result(p, p.communicate(timeout=switch_timeout(argv))), None
    except subprocess.TimeoutExpired:                    # communicate() can be called again without losing output
        return {"outcome": "running", "text": SWITCH_RUNNING}, p


class Store:
    """The in-memory history and the last built blob, shared by the sampler thread and the request threads."""
    # GET /api/switch's state, ONE tuple replaced whole (a poll reads it once, so it never sees a half-updated set): (what a rotator call is switching
    # while it runs, else None; when that switch started (epoch s); the last switch's {"outcome", "text", "since"}, since = its own start, which is how a
    # page tells its switch from another's). Only the one switch holding `refreshing` writes it, in turn: start, done, end.
    switch_state = (None, None, None)
    codex_refresh_error = None
    drift_failed_at = None
    drift_error = ""             # why that check failed

    def __init__(self):
        self.lock = threading.RLock()
        self.hist = load()
        self.refreshing = threading.Lock()      # the exclusive actions (a switch, a reset): one at a time, and never while a provider is refreshing (refresh_running)
        self.plocks = {pid: threading.Lock() for pid in PROVIDERS}      # one per provider: a refresh holds only the providers it reads
        self.blob = build(self.hist, time.time(), load_emails(), True, load_extra())

    def plock(self, pid):
        """The refresh lock of one provider (a Store built without __init__, the selftest's, makes its locks here)."""
        return self.__dict__.setdefault("plocks", {}).setdefault(pid, threading.Lock())

    def refresh_running(self):
        return any(l.locked() for l in self.__dict__.get("plocks", {}).values())

    def refresh_one(self, pid, now):
        """The live part of refreshing one provider -> (what it did, for the log; a Codex usage command still running, else None). The providers do not wait for each other."""
        if pid == "claude":
            try:
                return "probe %s" % probe_claude(), None
            except (OSError, subprocess.SubprocessError) as e:
                return type(e).__name__, None
        if pid == "codex":
            cmd = codex_usage_argv()
            err, p = run_codex_usage(cmd) if cmd else (None, None)     # first, so this refresh's sample reads its caches
            if cmd and p is None:
                self.codex_refresh_error = err
            if err:
                applog("refresh: %s" % err)
            return "still running" if p else err or ("updated" if cmd else "not set up"), p
        refresh_live(pid, now)
        return "read", None

    def refresh(self, pids):
        """Refresh the named providers AT ONCE, one thread and one lock each, then rebuild from what they wrote -> (blob, note, handed), or None when nothing could start
        (a switch or reset is running, or every named provider is already refreshing). A provider already refreshing is left to that run. A Codex usage command that outlives its
        wait is never killed: `handed` is then True, and its waiter keeps the Codex lock until it ends, the request included (codex_usage_wait)."""
        if self.refreshing.locked():
            return None
        got = [pid for pid in pids if self.plock(pid).acquire(blocking=False)]
        handed, mine, res = False, threading.Event(), {}
        try:
            if not got or self.refreshing.locked():     # the second look (the finally gives the locks back): a switch that took its lock after the first look has seen these held, or this stops
                return None
            now, procs = time.time(), {}

            def one(pid):
                try:
                    res[pid], procs[pid] = self.refresh_one(pid, now)
                except Exception as e:   # shortcut: one provider's failure is its own note in the log; the others and the rebuild still happen
                    applog("refresh: %s failed: %s: %s" % (pid, type(e).__name__, e))
                    res[pid], procs[pid] = "failed (%s)" % type(e).__name__, None
            ts = [threading.Thread(target=one, args=(pid,), daemon=True) for pid in got]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            p = procs.get("codex")
            if p is not None:               # never killed: from here its waiter owns the Codex lock, whatever happens below, until it and this request end
                handed = True
                threading.Thread(target=self.codex_usage_wait, args=(p, mine, self.plock("codex")), daemon=True).start()
            blob = self.take(only=set(got)) if len(got) < len(PROVIDERS) else self.take()      # the others keep their cached values: a refresh of one provider reads only that one
            applog("refresh: %s, %d providers" % (", ".join("%s %s" % kv for kv in res.items()), len(blob["providers"])))
            note = res.get("codex") if "codex" in res and res["codex"] not in ("updated", "not set up", "still running") else None     # a Codex command that could not run or failed is shown, not only logged
            return blob, note, handed
        finally:
            mine.set()
            for pid in got:
                if not (handed and pid == "codex"):
                    self.plock(pid).release()

    def import_codex(self, now, cdir=None):
        """Recorded points from the rollout logs modified since the last import (the mtime watermark lives in the provider cache)."""
        new = self.read_rollouts(now, cdir, mark=False)
        if new is not None:                 # a failed import leaves the watermark (read again next time, up to IMPORT_RETRIES in a row)
            self.append_rollouts(new)
            self.mark_import(now)

    def read_rollouts(self, now, cdir=None, rec=None, mark=True, changed=None):
        """The rollout points since the last import, as records; `rec` (this tick's sample, not saved yet) holds its bucket, so none lands on it; `changed`: see import_rollouts.
        With mark=False the watermark is left for the caller to move (mark_import) once the points and the sample are saved: a save that fails
        then re-reads the same logs next tick instead of skipping them. -> None when the import itself failed (the watermark is not moved), unless it
        has failed IMPORT_RETRIES times in a row: then -> [] and the watermark moves past those logs, so one that always fails cannot pin it.
        Also None when the provider cache cannot be read, since the watermark in it is unknown: a plain read would give {} there, which is a first run
        (since = now), and the mark_import that follows would then skip every log written since the real watermark. That is not counted as a failed import."""
        try:
            since = load_pcache(strict=True).get("codex_import") or now        # the first run has nothing to catch up on: --backfill covers the past
        except PcacheError as e:
            applog("codex import: provider cache unreadable, import skipped this tick: %s" % e)
            return None
        try:
            new, _ = import_rollouts(self.hist + ([rec] if rec else []), now, False, since, cdir, carry=True, changed=changed)
        except Exception as e:   # shortcut: a log we cannot read must not stop the sample
            self._import_fails = getattr(self, "_import_fails", 0) + 1
            applog("codex import error (%d in a row): %s: %s" % (self._import_fails, type(e).__name__, e))
            if self._import_fails < IMPORT_RETRIES:
                return None      # retried next tick from the same watermark
            self._import_fails = 0
            if mark:
                self.mark_import(now)
            return []            # still failing: give up on these logs, so one that always fails cannot pin the watermark for good
        self._import_fails = 0
        if mark:
            self.mark_import(now)
        return new

    def mark_import(self, now):
        """Move the rollout import watermark to `now`."""
        try:
            with pcache_txn() as cache:
                cache["codex_import"] = int(now)
        except PcacheError as e:                # the watermark stays where it was; the next import reads those logs again (it skips what the history has)
            applog("codex import: provider cache not updated: %s" % e)

    def append_rollouts(self, new):
        new = [r for r in new if not r.get("carry")]      # a carry record only feeds newest_codex
        if new:
            with hist_lock():
                stale = hist_sig() != _SIG      # someone else wrote since: take the file as it now is
                append_lines(new)
                self.hist = _read_hist()[0] if stale else sorted(self.hist + new, key=lambda h: h["t"])

    def drift_check(self, now, here=None, py=None, force=False, fetch=False, out=None, nofetch=False):
        """rotator-sync.py --check --quiet at most every DRIFT_EVERY, when the script sits next to this one. It writes .rotator-drift.json under STATE (--state, so QUOTA_STATE_DIR redirects it with everything else; the update journal belongs to the live folder, not to STATE); only 0 and 1 (files differ) complete a check. Exit 2 (argparse: an older rotator-sync that does not know --fetch or --no-fetch) runs the check once more without that flag. `force` ignores the interval (Settings' Check now; the recovery check after a timed-out update). `fetch` (Check now only) also passes --fetch: GitHub is asked, not just the clone as the last fetch left it. `nofetch` (the recovery check) passes --no-fetch: the clone is compared as it is, however old the last fetch, because the network is the likeliest reason the pull timed out. `out`, a list, gets rotator-sync's output text (stdout and stderr) appended, also when the check timed out (what it printed up to then): the recovery check reads its notes from it."""
        script = os.path.join(here or HERE, "rotator-sync.py")
        # shortcut: a failure is known in memory only, so a dashboard restarted after one waits the full DRIFT_EVERY; store it when that matters
        every = DRIFT_EVERY if self.drift_failed_at is None else DRIFT_RETRY
        with self.lock, pcache_txn() as cache:
            if not os.path.isfile(script) or (not force and now - (cache.get("drift_run") or 0) < every):
                return False
            cache["drift_run"] = int(now)           # first, so a hang or crash is not retried every sample
        why = ""
        try:
            argv = (py or PY) + [script, "--check", "--quiet"]
            tail = ["--state", os.path.join(STATE, ".rotator-drift.json")]
            r = run_bounded(argv + (["--fetch"] if fetch else ["--no-fetch"] if nofetch else []) + tail, 120, text=True, stdin=subprocess.DEVNULL, creationflags=CHILD_FLAGS)
            if (fetch or nofetch) and r.returncode == 2:         # argparse: this rotator-sync is older than the dashboard and has no --fetch / --no-fetch
                r = run_bounded(argv + tail, 120, text=True, stdin=subprocess.DEVNULL, creationflags=CHILD_FLAGS)
            if r.returncode not in (0, 1):
                said = [x.strip() for x in ((r.stdout or "") + "\n" + (r.stderr or "")).splitlines() if x.strip()]
                why = "exit code %d%s" % (r.returncode, ": " + said[-1] if said else "")
            if out is not None:
                out.append((r.stdout or "") + "\n" + (r.stderr or ""))
        except subprocess.TimeoutExpired as e:      # killed at the limit: what it printed before that (its recovery line comes first) is still the answer to "were the files put back"
            why = "it did not finish within 120 s"
            got = partial_output(e)
            if out is not None and got.strip():      # nothing printed before the limit says nothing: `out` stays empty, which the caller reads as "the check did not complete"
                out.append(got)
        except (OSError, subprocess.SubprocessError) as e:
            why = "it could not be started (%s)" % e
        self.drift_failed_at, self.drift_error = int(now) if why else None, scrub_update(why).rstrip(".")[:200]
        if why:
            applog("update check failed: %s" % self.drift_error)
        return True

    def update_info(self):
        """What the Settings page's Updates section shows: autoUpdate, the installer's state, when GitHub was last compared, what differs, and the installed commit
        (a git checkout's HEAD; otherwise the commit the files match, else the last one an update installed)."""
        d, c = read_drift(), load_pcache()
        names = [str(x) for x in d.get("differing") or []]
        held = held_state(d, c)
        done = c.get("updated") if isinstance(c.get("updated"), dict) else None
        ref = str(d.get("ref") or "")
        checkout = in_checkout()
        sha = ""
        if checkout:
            try:
                r = run_bounded(["git", "-C", HERE, "rev-parse", "--short", "HEAD"], 5, text=True, stdin=subprocess.DEVNULL, creationflags=CHILD_FLAGS)
                sha = (r.stdout or "").strip() if r.returncode == 0 else ""
            except (OSError, subprocess.SubprocessError):
                pass
        elif not names and ref:
            sha = ref.split(" ")[-1]
        elif done and done.get("sha"):
            sha = str(done["sha"])
        if self.drift_failed_at is not None:
            # Keep the last comparison for installed-build identification. An old
            # difference list does not authorize an automatic update after a failed check.
            names, held = [], None
            d = dict(d, fetchFailed=True, fetchFailedAt=self.drift_failed_at, fetchError=self.drift_error)
        return {"auto": autoupdate_enabled(), "state": UPDATE["state"], "text": UPDATE["text"], "restart": UPDATE["restart"], "checkout": checkout, "installed": sha, "held": held, "differing": names,
                "checked": int(_f(d.get("checked")) or 0) or None, "done": done, "fetched": int(_f(d.get("fetched")) or 0) or None,
                "checkFailed": self.drift_failed_at is not None,      # the check itself failed: nothing was compared (fetchFailed alone: compared with the clone as the last fetch left it)
                "fetchFailed": d.get("fetchFailed") is True, "fetchError": scrub_update(str(d.get("fetchError") or ""))[:200], "fetchFailedAt": int(_f(d.get("fetchFailedAt")) or 0) or None}

    def publish_update(self):
        """/api/data serves self.blob, which only a rebuild replaces: copy the live UPDATE state (state, text, attempt, restart) and the serverStale flag into the served blob now, so a page waiting on an update sees what is true
        now and not what the last rebuild saw. Under self.lock, so an older copy never overwrites a rebuild's."""
        with self.lock:
            b = getattr(self, "blob", None)
            if isinstance(b, dict) and isinstance(b.get("update"), dict):
                b["update"] = dict(b["update"], state=UPDATE["state"], text=UPDATE["text"], attempt=UPDATE["attempt"], restart=UPDATE["restart"], held=held_state(read_drift(), load_pcache()))      # restart: a restart is on its way, so another page does not offer Update now meanwhile; held: a failed restart has just been recorded, or the hold has been cleared (update_hold: by an update that installed different server files, or by a server running the held code once it has started)
                if "serverStale" in b:
                    b["serverStale"] = server_stale()

    restart = None      # serve() sets it: a callable that swaps this server for a new one; the selftest's fakes have none
    restart_why = ""    # serve()'s restart sets it when it returns False: why, for the page
    wait_logged = 0.0   # auto_update: when it last logged that the provider cache cannot be read (epoch s)

    def update(self, auto=False, run=run_bounded, delay=0.0, now=None):
        """Install what GitHub has: rotator-sync --pull (all or nothing, with its journal and backups: it is not reimplemented here), then, when a server file (usage-history.py or dashboard_settings.py) was replaced,
        restart the server `delay` s later (so a request's answer is out first). One at a time and never beside a refresh, switch or reset -> {"outcome": "ok" | "error" | "busy" | "none",
        "text", "restart", "attempt"} ("attempt" only once the update has started: the id the page compares with /api/data's update.attempt). The exclusive lock is kept while a restart is on its way; the restart gives it
        back only when it could not happen. Every change of UPDATE is published to the served blob (publish_update)."""
        now = time.time() if now is None else now
        script = os.path.join(HERE, "rotator-sync.py")
        if in_checkout():
            return {"outcome": "error", "text": UPDATE_CHECKOUT, "restart": False}
        if not os.path.isfile(script):
            return {"outcome": "error", "text": "rotator-sync.py is missing next to the dashboard.", "restart": False}
        if not self.refreshing.acquire(blocking=False):
            return {"outcome": "busy", "text": "Another action is running; try again in a minute.", "restart": False}
        if self.refresh_running():
            self.refreshing.release()
            return {"outcome": "busy", "text": "A refresh is running; try again in a minute.", "restart": False}
        restarting, handed, names, attempt = False, False, [], 0
        try:      # everything from here on is inside it: whatever raises (publishing the state, reading the drift file) must give `refreshing` back and not leave "running"
            UPDATE.update(state="running", text="", attempt=int(time.time() * 1000), restart=False)
            attempt = UPDATE["attempt"]
            self.publish_update()
            names = [str(x) for x in read_drift().get("differing") or []]
            try:
                r = run(PY + [script, "--pull", "--state", os.path.join(STATE, ".rotator-drift.json")], 300, text=True, stdin=subprocess.DEVNULL, creationflags=CHILD_FLAGS)
                out = (r.stdout or "") + "\n" + (r.stderr or "")
                ok, text, restarting = update_outcome(r.returncode, out)
                if ok:
                    self.drift_failed_at = None
                if ok and not restarting and read_server_sig() != SERVER_SIG:
                    restarting = True      # the server files on disk are not the ones this process loaded: an earlier update's restart failed, so this one retries it
                applog("update output: " + " | ".join([scrub_update(x.strip())[:900] for x in out.splitlines() if x.strip()][-40:]))
            except (OSError, subprocess.SubprocessError) as e:
                ok, text = False, "The update did not run: %s. Nothing was changed." % type(e).__name__
                if isinstance(e, subprocess.TimeoutExpired):
                    rec = []
                    applog("update output (timed out): " + " | ".join([scrub_update(x.strip())[:900] for x in partial_output(e).splitlines() if x.strip()][-40:]))      # the killed pull's own words: the only record of what it did
                    try:
                        self.drift_check(now, force=True, nofetch=True, out=rec)      # the killed --pull may have left a swap half done: this --check runs rotator-sync's journal recovery now, not at the next 6-hourly check, and does not fetch (the network is the likeliest reason the pull hung)
                    except Exception as e2:   # shortcut: best effort, the failure text is already set
                        applog("update: recovery check failed: %s: %s" % (type(e2).__name__, e2))
                    applog("update recovery output: " + " | ".join([scrub_update(x.strip())[:900] for x in "\n".join(rec).splitlines() if x.strip()][-40:]))
                    text = timeout_text(type(e).__name__, rec)
            applog("update%s: %s" % (" (automatic)" if auto else "", text))
            after = read_drift()
            sha, blobs = ref_sha(after), drift_blobs(after)      # the commit this pull installed (the pull records it as the drift state's ref), and its server files' blob ids
            try:
                with pcache_txn() as c:
                    held = migrate_hold(c)      # read here, strictly and under the lock; the hold is its own key, so this record is only the last attempt and the backoff always works
                    c["update_try"] = {"at": int(now), "ok": ok, "sig": "|".join(sorted(names))}
                    if ok and held and hold_superseded(held, sha, blobs):
                        c.pop("update_hold", None)      # what was installed is not the held code: nothing left to hold back (installing the held code again leaves it: restart_job and the new server's start settle that)
                    if ok and text != "Already up to date.":
                        c["updated"] = {"at": int(now), "sha": sha, "restart": restarting, "notes": update_notes(out)}
            except (PcacheError, OSError, TimeoutError) as e:
                applog("update: not recorded: %s" % e)
            UPDATE.update(state="idle" if ok else "failed", text="" if ok else text, restart=restarting)
            self.publish_update()
            if restarting:
                threading.Thread(target=self.restart_job, args=(delay, "|".join(sorted(names)), sha, blobs), daemon=True).start()
                handed = True
            else:
                try:
                    with self.lock:
                        self.rebuild(time.time())       # the drift banner goes, the page files are new already
                except Exception as e:   # shortcut: the update is done; a page that cannot be rebuilt now is rebuilt at the next sample
                    applog("update: page rebuild failed: %s: %s" % (type(e).__name__, e))
            return {"outcome": "ok" if ok else "error", "text": text, "restart": restarting, "attempt": attempt}
        finally:
            if not handed:
                if UPDATE["state"] == "running":      # an exception nothing above expected: the banner must not say "Updating" for good
                    et = sys.exc_info()[0]
                    UPDATE.update(state="failed", text="The update stopped unexpectedly (%s)." % (et.__name__ if et else "no reason known"))
                UPDATE["restart"] = False
                try:
                    self.publish_update()
                except Exception as e3:   # shortcut: the lock below must come back whatever happens here
                    applog("update: could not publish the update state: %s: %s" % (type(e3).__name__, e3))
                self.refreshing.release()

    def restart_job(self, delay, sig="", sha="", blobs=None):
        """The restart after an update. Never returns when it works (the process is replaced); when it cannot, the old server carries on and says so. `sig`, `sha`, `blobs`: the files that differed, the commit installed,
        and drift_blobs of that commit. When the new code crashed at start (RESTART_EXITED), the update is recorded as a held-back bad one
        (update_hold, with those server files' blob ids and the code's id), so auto_update does not install that code again; a server that was only not ready in time (RESTART_NOT_READY) is not held, and a hold already there is left as it is.
        The way back the page names is worked out from the files on disk (restart_failed_text), not stored. The hold is cleared by an update that installs different server files (update), and by a server running the held code once it
        has started (a retry that works, or the next sign-in: serve, then every auto_update, clear_update_hold); a retry that does not start keeps it."""
        time.sleep(delay)
        why = ""
        try:
            ok = bool(self.restart and self.restart())
            if not ok:
                why = self.restart_why if self.restart else "this copy has no restart"
        except Exception as e:   # shortcut: whatever goes wrong, the old server must stay up and the lock must come back
            applog("update: restart failed: %s: %s" % (type(e).__name__, e))
            ok, why = False, type(e).__name__
        if not ok:
            if why.startswith(RESTART_EXITED):      # the new code crashed at start: re-running the installer would stop the working server and start that code again, and the next automatic update would do the same; going back is the way out
                try:
                    with pcache_txn() as c:
                        c["update_hold"] = {"at": int(time.time()), "sig": sig, "sha": sha, "serverBlobs": blobs, "code": hashlib.sha1(read_server_sig()).hexdigest()[:10]}
                except (PcacheError, OSError, TimeoutError) as e:
                    applog("update: could not record the failed restart: %s" % e)
                text = restart_failed_text(why)
            elif why.startswith(RESTART_NOT_READY):      # not ready in time: new code that hangs, or a slow start; the old server carries on and Update now tries again, nothing is held back
                text = restart_slow_text()
            else:
                text = "Installed, but the dashboard could not restart itself: %s. Re-run usage-app-install.ps1 (it stops the running dashboard and starts it again)." % (why or "it gave no reason")
            UPDATE.update(state="restart_failed", text=text, restart=False)
            try:
                self.publish_update()      # before the lock is given back: a page polling /api/data sees the failure now, not at the next rebuild
            finally:
                self.refreshing.release()

    def auto_update(self, now, cfg=None):
        """The sampler's share: install what GitHub has once the drift check has found something, unless autoUpdate is off, anything else is running, or the same files
        failed less than UPDATE_RETRY ago, or an update installed server files that would not start and GitHub still has those files. -> what update_decision said. Every call first retries clear_update_hold (a clear that could not take the
        cache lock at the server's start): this server may be running the held code."""
        if in_checkout():
            return "checkout"
        if self.drift_failed_at is not None:
            return "check failed"
        clear_update_hold(3)
        drift = read_drift()
        names = [str(x) for x in drift.get("differing") or []]
        auto, busy, ref, blobs = autoupdate_enabled(cfg), self.refreshing.locked() or self.refresh_running(), ref_sha(drift), drift_blobs(drift)
        act = update_decision(names, auto, busy, None, now, ref, blobs, None)      # nothing differs, autoUpdate is off, something else is running: decided without the cache
        if act != "apply":
            return act
        try:
            c = load_pcache(strict=True)      # a cache that cannot be read is not "no hold": wait, do not install code that may be held
        except PcacheError as e:
            if time.time() - self.wait_logged >= 3600:      # the cache stays broken until the owner repairs it: said once an hour, not at every sample
                self.wait_logged = time.time()
                applog("update: not decided, the provider cache cannot be read: %s" % e)
            return "wait"
        act = update_decision(names, auto, busy, c.get("update_try"), now, ref, blobs, update_hold_of(c))
        if act == "apply":
            self.update(auto=True, now=now)
        return act

    def credits_read(self, label, now, fetch=http_json, force=False, ver=None, login=app_login):
        """Read one Claude seat's reset credits into the provider cache (`credits`: {seat: {ts, eligible, grants, next, hold, sig, note}}; `sig` only with a scope hold). `next` is claimed before the
        call, so a crash is not retried every sample; `hold` (429 and 401/403) is respected even by a forced read; "pending" (an app login whose organization is
        not known yet) sets no hold but a short `next` (CREDITS_PENDING_RETRY, for the first CREDITS_PENDING_TRIES - 1 reads in a row, then the ordinary interval) and a note;
        the run is counted in the entry's `pend`, which any other result clears. credits_tick reads a seat with that note early (forced, whatever is left of `next`) once its
        organization is recorded. A scope hold (NOTE_SCOPE) lapses as soon as the seat's app login or token.txt changes (`sig`, see cred_sig): the seat is then read at once, whatever is left of `next`. "org" (an app login with no entry for the seat's organization) sets only its note, "unreadable" (a saved app login the helper read but could not decrypt) sets only its own note, which a later "fail" leaves and an ok read clears, and "fail" (a failed call, or a helper
        that gave no answer) sets nothing and clears a pending or org note: none of them holds the seat, and all are asked again at the ordinary interval. Returns the read's state, "stale"
        when a later read owns the entry, or None when it was skipped."""
        with self.lock, pcache_txn() as cache:
            e = cache.setdefault("credits", {}).setdefault(label, {})
            sig = cred_sig(label)                       # taken before the call: a change made while it runs is seen by the next read
            if scope_lapsed(e, label):
                e.pop("hold", None), e.pop("sig", None)     # the credentials changed since the scope refusal: asked again now, ignoring `next`; the answer decides what is held
            elif now < (e.get("hold") or 0) or (not force and now < (e.get("next") or 0)):
                return None
            e["next"] = int(now + CREDITS_EVERY)
            e["gen"] = gen = (e.get("gen") or 0) + 1        # a later read of this seat (say a forced one after a reset) makes this one stale
        # A failed HTTP request is not evidence that a saved login is unreadable.
        login_failed = False

        def tracked_login(seat):
            nonlocal login_failed
            result = login(seat)
            login_failed = result[0] == "fail"
            return result

        state, rd = read_credits(label, now, fetch, ver or claude_version(now), tracked_login)
        with self.lock, pcache_txn() as cache:
            e = cache.setdefault("credits", {}).setdefault(label, {})
            if e.get("gen") != gen:
                return "stale"                          # a read started after this one owns the seat's entry: this answer is older, dropped; the entry (its notes too) is left to that read
            if login_failed:
                e["loginFailures"] = (e.get("loginFailures") if type(e.get("loginFailures")) is int else 0) + 1
                if e["loginFailures"] >= 3 and e.get("note") in (None, NOTE_PENDING, NOTE_APP_ORG):
                    e["note"] = NOTE_LOGIN_BUSY
            else:
                e.pop("loginFailures", None)
                if e.get("note") == NOTE_LOGIN_BUSY:
                    e.pop("note")
            if state != "pending":
                e.pop("pend", None)                     # the run of pending reads is over
            if state == "scope" or e.get("note") == NOTE_SCOPE:     # a reading from before the refusal must not come back when a later failure replaces the note
                for k in ("ts", "eligible", "grants", "nextId"):
                    e.pop(k, None)
            if state == "ok":
                e.update(ts=rd["ts"], eligible=rd["eligible"], grants=rd["grants"])
                e.pop("note", None), e.pop("hold", None), e.pop("sig", None), e.pop("nextId", None)
                if rd.get("nextId"):
                    e["nextId"] = rd["nextId"]
            elif state in ("rl", "auth", "scope"):
                e["hold"] = int(now + (SCOPE_HOLD if state == "scope" else CREDITS_EVERY))
                e["note"] = {"rl": "rate limited", "auth": "sign-in needed", "scope": NOTE_SCOPE}[state]
                e.pop("sig", None)
                if state == "scope":
                    e["sig"] = sig
            elif state == "expired":
                e["note"] = NOTE_APP_EXPIRED
            elif state == "unreadable":
                e["note"] = NOTE_APP_UNREADABLE         # no hold either; only an ok read (or a read of the setup-token that ends in "none") takes it away, a transient "fail" does not
            elif state == "org":
                e["note"] = NOTE_APP_ORG                # no hold and no short retry: the ordinary interval re-reads it (the login may be refreshed meanwhile)
            elif state == "pending":
                # No hold, but not the 6 h wait either: the organization is recorded by the seat's next usage probe (the rotator's own, or the dashboard's Refresh,
                # which runs claude-cli-account.ps1 --status). Refresh does not read credits itself: the sampler's credits_tick does, once `next` is due or the organization is recorded.
                # After CREDITS_PENDING_TRIES in a row the seat is asked at the ordinary interval again (`next` was claimed at that above): it is not being probed (credits_tick still reads it early once its organization is recorded).
                e["pend"] = (e["pend"] if isinstance(e.get("pend"), int) else 0) + 1
                if e["pend"] < CREDITS_PENDING_TRIES:
                    e["next"] = int(now + CREDITS_PENDING_RETRY)
                e["note"] = NOTE_PENDING
            elif e.get("note") in (NOTE_PENDING, NOTE_APP_ORG) or (state == "none" and e.get("note") == NOTE_APP_UNREADABLE):
                e.pop("note", None)                     # "none" / "fail": the organization is no longer what is being waited for; "none": there is no longer a saved login to be unreadable
        return state

    def credits_tick(self, now, fetch=http_json, cfg=None, labels=None):
        """The sampler's share: at most ONE seat per tick, the one whose next read is oldest and due; seats without a token file are not read. A seat whose entry
        says it is waiting for its organization (NOTE_PENDING) is due as soon as that is recorded (a cheap file check), whatever is left of its back-off; only a hold
        still holds it, except a scope hold, which lapses (the seat is due at once) when the seat's app login or token.txt has changed since the refusal. Off with claudeResetCredits:false."""
        if not credits_enabled(cfg):
            return None
        with self.lock:
            cr = load_pcache().get("credits") or {}

        def due_at(l):
            e = cr.get(l) or {}
            if scope_lapsed(e, l):
                return 0, l, False
            if e.get("note") == NOTE_PENDING and claude_org(l):
                return hold_of(e, l), l, True
            return max(e.get("next") or 0, hold_of(e, l)), l, False
        due = sorted(due_at(l) for l in (token_seats() if labels is None else labels))
        if not due or due[0][0] > now:
            return None
        at, label, early = due[0]
        return label, self.credits_read(label, now, fetch, force=early)

    def rebuild(self, now):
        blob = build(self.hist, now, load_emails(), True, load_extra())
        if self.drift_failed_at is not None:
            blob.pop("drift", None)
        error = self.codex_refresh_error
        if error:
            for provider in blob["providers"]:
                if provider["id"] == "codex":
                    provider["note"] = " ".join(filter(None, (provider.get("note"), error)))
        self.blob = blob
        render(dict(self.blob, app=False))
        return self.blob

    def take(self, force=False, only=None):
        """Sample, merge with the session logs, save, rebuild. `only`: the providers whose live reads this take may do (a refresh of some providers); None reads them all."""
        staged = sample_live(time.time(), force, only)
        with self.lock:
            now = time.time()       # local seat reads, reset marks and history belong to the locked snapshot, after any intervening action
            rec = sample(now, staged=staged)
            new = self.read_rollouts(now, mark=False, changed={s: v["lg"] for s, v in (rec.get("codex") or {}).items() if v.get("lg")})       # first, and every point of them, so the sample is merged with all the logs saw
            rec = newest_codex(rec, self.hist, new or [])
            self.hist = save(self.hist, rec, now)
            lift_awaits(rec.get("codex") or {}, load_pcache().get("codex_pending"))     # the session logs can carry a reading newer than any cache: it settles a wait too
            held = {h["t"] // BUCKET5 for h in self.hist if "codex" in h}     # as on disk after save: the sample's bucket, and any point a failed earlier append or a --backfill wrote
            self.append_rollouts([r for r in new or [] if r["t"] // BUCKET5 not in held])     # (carry records are dropped there)
            if new is not None:
                self.mark_import(now)                       # only now, and only after a good import: otherwise the logs are read again
            return self.rebuild(now)

    def codex_reset(self, seat, script, popen=subprocess.Popen):
        """Apply one banked reset on a Codex seat (the caller holds `refreshing`). Returns {"outcome", "text"}. The redeem script runs on a thread of its own and
        is never killed: still running after RESET_TIMEOUT s, the outcome is "running", that thread keeps `refreshing` until the script ends (other actions get
        409 meanwhile), and the caller must NOT release the lock. Before it runs, the seat is marked unconfirmed; a seat still marked is refused, because a
        second run would mint a second claim. Only the script's own clear answer or the user's Clear (codex_reset_clear) lifts the mark: a reading proves
        nothing (a count can drop for another reason, or before the claim lands). One exception: a reset the script confirmed (`redeemed` or `alreadyRedeemed`)
        whose follow-up read failed leaves an "await" mark instead (see codex_reset_job), which the first reading taken after it lifts (lift_awaits: in sample()
        on the cache readings, and in take() on the reading merged with the session logs)."""
        with self.lock, pcache_txn() as c:
            pend = c.setdefault("codex_pending", {})
            if seat in pend:
                if isinstance(pend[seat], dict) and pend[seat].get("await"):
                    return {"outcome": "error", "text": "A reset on seat %s was just applied and its new reading has not arrived yet; Apply comes back when it "
                                                        "does." % seat}
                return {"outcome": "error", "text": "The last reset on seat %s is unconfirmed. Check codex-usage; if the reset was not used, use Clear on that "
                                                    "seat, then apply again." % seat}
            pend[seat] = {"at": int(time.time()), "id": secrets.token_urlsafe(16)}      # the id is what a Clear names: a mark replaced by a newer reset is not the one the page showed
        box, hand, done = {}, threading.Lock(), threading.Event()

        def job():
            try:
                box["res"] = self.codex_reset_job(seat, script, popen)
            except Exception as e:   # shortcut: same broad catch as the handlers
                applog("codex reset error: %s: %s" % (type(e).__name__, e))
                box["res"] = {"outcome": "error", "text": "The reset did not go through: %s." % type(e).__name__}
            finally:
                with hand:
                    done.set()
                    handed = box.get("handed")
                if handed:
                    self.refreshing.release()
        threading.Thread(target=job, daemon=True).start()
        done.wait(RESET_TIMEOUT)
        with hand:
            if done.is_set():
                return box["res"]
            box["handed"] = True
        applog("codex reset: seat %s -> still running after %d s; waiting for it" % (seat, RESET_TIMEOUT))
        return {"outcome": "running", "text": RESET_RUNNING}

    def codex_reset_clear(self, seat, rid):
        """Drop a seat's unconfirmed-reset mark by hand (the caller holds `refreshing`): the user checked codex-usage and the reset was not used. `rid` is the mark
        the page showed ("" or None for a mark written before ids existed): when the mark has changed meanwhile (cleared, then replaced by a newer reset) it is
        refused and left alone, as `claude_reset_clear` does."""
        with self.lock:
            with pcache_txn() as c:
                pend = c.get("codex_pending") or {}
                cur = pend.get(seat)
                if cur is not None and ((cur.get("id") if isinstance(cur, dict) else None) or "") != (rid or ""):
                    return {"outcome": "error", "text": "That pending reset changed; reload to see it."}
                had = pend.pop(seat, None) is not None
            if had:
                applog("codex reset: seat %s unconfirmed mark cleared by hand" % seat)
                self.rebuild(time.time())
        return {"outcome": "ok", "text": "Cleared. Apply reset is back on seat %s." % seat} if had else \
            {"outcome": "error", "text": "Seat %s has no unconfirmed reset to clear." % seat}

    def codex_reset_job(self, seat, script, popen):
        """The reset itself, then the reading taken after it recorded; the unconfirmed mark dropped only when the answer was clear. A `redeemed` or
        `alreadyRedeemed` answer whose follow-up read failed has no reading to show, so the page would still offer Apply on the pre-reset one: the mark
        becomes an "await" mark (fresh id), and the first reading newer than it, from the cache or the session logs, lifts it (lift_awaits). Once the
        answer is `redeemed` or `alreadyRedeemed` nothing after it may make the reset look failed: a mark that cannot be settled (the provider cache cannot be written; the earlier
        unconfirmed mark then stays), a reading that cannot be saved, or a page that cannot be rebuilt, is only logged (the same as reread_usage for Claude); for any other answer
        such a failure still raises."""
        res, settled, new = run_reset(seat, script, popen)
        applog("codex reset: seat %s -> %s%s" % (seat, res["outcome"], "" if settled else " (unconfirmed)"))
        # the credit is spent once the answer is `redeemed` or `alreadyRedeemed`: what is recorded or rebuilt after that (the mark, a reading that cannot be saved, a page that cannot be
        # rebuilt, a read-only usage-dashboard.html) is then only logged, never reported as a reset that did not go through (as reread_usage does for Claude)
        spent = res.get("outcome") in ("redeemed", "alreadyRedeemed")
        with self.lock:
            now = time.time()
            try:
                with pcache_txn() as cache:
                    if settled and spent and not new:      # either way the credit is spent and the page's reading predates it
                        cache.setdefault("codex_pending", {})[seat] = {"at": int(now), "id": secrets.token_urlsafe(16), "await": True}
                    elif settled:
                        cache.setdefault("codex_pending", {}).pop(seat, None)
                    if new:
                        cache.setdefault("codex_fresh", {})[seat] = new       # sample() prefers it until the seat's own cache is newer
            except (PcacheError, OSError, TimeoutError) as e:
                if not spent:
                    raise
                # the unconfirmed mark codex_reset wrote before the run is then still in the cache, which keeps Apply off: the safe state (a second reset is never offered on a credit that
                # may already be spent); Clear by hand lifts it once codex-usage shows the refilled limit
                applog("codex reset: recording the reset failed: %s: %s" % (type(e).__name__, e))
            try:
                if new:
                    last = next((dict(h["codex"]) for h in reversed(self.hist) if h.get("codex") and not h.get("b")), {})      # a sampled record: a --backfill ("b") one lists only the seats the logs showed, and rollout_records drops the seats a sampled record lacks
                    last[seat] = dict(new, **{k: v for k, v in (last.get(seat) or {}).items() if k == "lg"})
                    self.hist = save(self.hist, {"t": int(now), "codex": last}, now)
            except Exception as e:   # shortcut: same broad catch as the handlers
                if not spent:
                    raise
                applog("codex reset: saving the reading after the reset failed: %s: %s" % (type(e).__name__, e))
            try:
                self.rebuild(now)
            except Exception as e:   # shortcut: same broad catch as the handlers
                if not spent:
                    raise
                applog("codex reset: page rebuild after the reset failed: %s: %s" % (type(e).__name__, e))
        return res

    def switch(self, provider, role, seat, popen=subprocess.Popen, here=None):
        """Run one rotator action (the caller holds `refreshing`), log it, and rebuild, which reads the in-use seats again so the badges move. A rotator still
        running after switch_timeout() s is never killed: a background thread takes over `refreshing` (other actions get 409 meanwhile), waits for it with no
        upper bound, logs and rebuilds, then releases the lock. The result's outcome is then "running" and the caller must NOT release the lock."""
        what = "%s %s%s" % (provider, role, " " + seat if seat else "")
        argv = switch_argv(provider, role, seat, here)
        since = time.time()
        self.switch_state = (what, since, None)    # a poll during this switch must not read the previous one's result as this one's
        try:
            res, p = run_switch(argv, popen)
            res = dict(res, since=since)           # the reply names its own switch; the handler reads no shared state after the hand-off
            if p is None:
                self.switch_done(what, res, since)
                return res
            applog("switch: %s -> still running after %d s (pid %s); waiting for it" % (what, switch_timeout(argv), p.pid))
            threading.Thread(target=self.switch_wait, args=(what, p, since), daemon=True).start()
        except BaseException:
            self.switch_end(since)
            raise
        return res

    def switch_end(self, since):
        """The switch that started at `since` is over: nothing is running (its result, if any, stays)."""
        s = self.switch_state
        self.switch_state = (None, since, s[2])

    def switch_wait(self, what, p, since):
        """The waiter for a rotator that outlived switch_timeout(): its outcome, logged and rebuilt, then `refreshing` back, whatever happens."""
        try:
            try:
                res = switch_result(p, p.communicate())
            except Exception as e:   # shortcut: a broken pipe must not keep the lock
                res = {"outcome": "error", "text": "Lost track of the rotator: %s." % type(e).__name__}
            self.switch_done(what, res, since)
        except Exception as e:   # shortcut: same broad catch as the handlers
            applog("switch error: %s: %s" % (type(e).__name__, e))
        finally:
            self.switch_end(since)
            self.refreshing.release()

    def codex_usage_wait(self, p, handler=None, lock=None):
        """The waiter for a Codex usage command that outlived SWITCH_TIMEOUT: wait for it with no upper bound (and for the refresh `handler` event,
        so the lock outlives the request's own work too), sample again so its caches are read, then the lock back (the Codex refresh lock; `refreshing` by default),
        whatever happens."""
        try:
            try:
                p.wait()
            except Exception as e:   # shortcut: whatever happens, the lock must come back
                applog("refresh: lost track of the Codex usage command: %s" % type(e).__name__)
            if handler is not None:
                handler.wait()
            self.codex_refresh_error = None if p.returncode == 0 else "The Codex usage command failed (exit %s). Codex was not updated." % p.returncode
            self.take(force=True)
            applog("refresh: Codex usage command finished (exit %s)" % p.returncode)
        except Exception as e:   # shortcut: same broad catch as the handlers
            applog("refresh error: %s: %s" % (type(e).__name__, e))
        finally:
            (lock or self.refreshing).release()

    def switch_done(self, what, res, since):
        self.switch_state = (what, since, dict(res, since=since))     # the result, tagged with its switch; still "running" until the rebuild is done
        try:
            applog("switch: %s -> %s" % (what, res["text"]))
            with self.lock:
                self.rebuild(time.time())
        finally:                    # after the rebuild, so a page that sees it finished reloads the new seats
            self.switch_end(since)

    def claude_reset(self, seat, kind, fetch=None, new_id=None, resend_rid=None, login=app_login):
        """Apply one banked Claude reset of `kind` on `seat` (the caller holds `refreshing`), then re-read that seat's credits and, when the reset is confirmed
        (`redeemed` or `alreadyRedeemed`), every seat's usage (reread_usage). The grant is picked here, from
        the last reading, never taken from the page. A confirmed reset is never reported as failed because the cache write that settles it fails: that is logged and the claim stays pending (see below). The claim (grant id + request id) is saved per seat and kind before the call and kept while the outcome
        is unconfirmed; until it settles, every click resends that same claim, even when a later reading no longer lists its grant (a lost answer to a
        claim that landed), so a retry can never spend a second grant. A confirmed reset also takes its grant off the cached reading at once (spend_grant; for an
        `alreadyRedeemed` answer only when that reading is not clearly newer than the claim's previous send: see spend_grant). `resend_rid` (the page's "Resend pending" dialog) asks for that claim only:
        settled meanwhile (by another window), it is refused, never a new claim. Returns {"outcome", "text"}."""
        now = time.time()
        ver = claude_version(now)       # the version and the token are resolved BEFORE the claim is stamped (either can take a while), so `sentAt` is taken right before the POST
        (tok, why), org = seat_token(seat, login), claude_org(seat)
        refusal = reset_refusal(seat, tok, why, org)        # a seat that cannot send stamps and saves nothing
        with self.lock, pcache_txn() as cache:
            key = seat + ":" + kind
            claims = {k: v for k, v in (cache.get("credits_claims") or {}).items() if isinstance(v, dict)}     # kept, whatever their age, until a resend settles them
            resend = bool((claims.get(key) or {}).get("gid"))     # an earlier, unconfirmed claim is sent again
            prev_send = None                                    # the latest send before this one, for spend_grant; a first send has none (set to this send's own stamp below)
            if resend_rid is not None and not (resend and claims[key].get("id") == resend_rid):
                return {"outcome": "error", "text": "That pending reset was already settled; reload to see the result."}
            if resend:
                prev_send = claims[key].get("sentAt", claims[key].get("at"))
            if not resend:                                      # nothing pending for this seat and kind: a grant from the last reading
                gs = usable_grants((cache.get("credits") or {}).get(seat) or {}, kind, now)
                if not gs:
                    return {"outcome": "noCredit", "text": "Seat %s has no %s to apply." % (seat, CREDIT_KINDS[kind].lower())}
                if not refusal:
                    old = claims.pop(seat + ":" + gs[0]["id"], None)    # a claim saved under the older per-grant key keeps its request id
                    resend = bool(old and old.get("id"))
                    if resend:
                        prev_send = old.get("sentAt", old.get("at"))
                    claims[key] = {"id": old["id"] if old and old.get("id") else (new_id or (lambda: secrets.token_urlsafe(16)))(), "gid": gs[0]["id"], "at": int(now)}
            if not refusal:
                claims[key]["sentAt"] = sent = int(time.time())     # every send, the first and each resend, is stamped here, under this lock, right before the POST (the token is already in hand)
                if prev_send is None:
                    prev_send = sent
                cache["credits_claims"] = claims
                gid, rid = claims[key]["gid"], claims[key]["id"]
        if refusal:
            res, settled = refusal, None
        else:
            res, settled = consume_reset(seat, kind, gid, rid, fetch or (lambda r: http_json(r, CONSUME_TIMEOUT)), ver, token=tok)
        keep = settled is False or (settled is None and resend)    # a refusal of the resend proves nothing about the earlier claim
        applog("claude reset: seat %s %s -> %s%s" % (seat, kind, res["outcome"], " (unconfirmed)" if settled is False else " (refused; the earlier claim is kept)" if keep else ""))
        landed = settled and res["outcome"] in ("redeemed", "alreadyRedeemed")
        if not keep:
            try:
                with self.lock, pcache_txn() as cache:
                    (cache.get("credits_claims") or {}).pop(key, None)
                    if landed:
                        ce = cache.setdefault("credits", {}).setdefault(seat, {})
                        ce["gen"] = (ce.get("gen") or 0) + 1        # with the spend, atomically: a read already in flight was asked before it, and its answer would restore the spent grant
                        spend_grant(cache, seat, gid, now, prev_send if res["outcome"] == "alreadyRedeemed" else None)        # the follow-up read below is refused while the seat is held (429 / sign-in / scope): the page must not offer the spent grant again meanwhile
            except (PcacheError, OSError, TimeoutError) as e:
                if not landed:
                    raise
                # the reset landed, so it is never reported as failed: the claim then stays pending, and a later Apply resends it with the same request id, which Claude answers
                # "already applied" (alreadyRedeemed: nothing more is used, so no second grant is spent) and settles it then
                applog("claude reset: recording the reset failed: %s: %s" % (type(e).__name__, e))
        try:
            self.credits_read(seat, time.time(), fetch or http_json, force=True)      # still honours a 429 / sign-in hold
        except Exception as e:   # shortcut: same broad catch as the handlers. A landed reset must not be reported as failed; otherwise the error is the answer
            if not landed:
                raise
            applog("claude reset: credits read after the reset failed: %s: %s" % (type(e).__name__, e))
        if landed:
            self.reread_usage()             # the usage readings predate the reset: read them again, or the seat stays shown capped and the pool depleted
        else:
            with self.lock:
                self.rebuild(time.time())
        return res

    def reread_usage(self):
        """The live Claude read Refresh runs (probe_claude: every seat's usage cache rewritten), then a forced sample and rebuild. Used after a confirmed Claude
        reset (the caller holds `refreshing`). A probe that fails is logged and the sample still runs. The reset has already landed here, so nothing in this
        read may make it look failed: a sample that raises is logged and the page is rebuilt from what it has instead, and a rebuild that raises too
        (a page export that cannot be written) is only logged."""
        try:
            rc = probe_claude()
        except (OSError, subprocess.SubprocessError) as e:
            rc = type(e).__name__
        applog("claude reset: usage read again -> %s" % rc)
        try:
            self.take(force=True)
        except Exception as e:   # shortcut: same broad catch as the handlers; the reset itself succeeded
            applog("claude reset: sample after the reset failed: %s: %s" % (type(e).__name__, e))
            try:
                with self.lock:
                    self.rebuild(time.time())
            except Exception as e:   # the page export can fail the same way (a read-only usage-dashboard.html): still not the reset's failure
                applog("claude reset: page rebuild after the reset failed: %s: %s" % (type(e).__name__, e))

    def claude_reset_clear(self, seat, kind, rid):
        """Drop a pending Claude claim (seat + kind) by hand (the caller holds `refreshing`): a resend of it never got an answer Claude recognises, so it would stay
        pending, and resent, forever. The user checked that the reset was not used. The next Apply then starts a new claim with a new request id. `rid` is the
        claim the page showed: when the pending claim has changed meanwhile (settled, or replaced by a new one) it is refused and left alone, as `claude_reset` does."""
        key = seat + ":" + kind
        with self.lock:
            with pcache_txn() as c:
                claims = c.get("credits_claims") or {}
                cur = claims.get(key)
                if isinstance(cur, dict) and cur.get("id") != rid:
                    return {"outcome": "error", "text": "That pending reset changed; reload to see it."}
                had = claims.pop(key, None) is not None
            if had:
                applog("claude reset: seat %s %s pending claim cleared by hand" % (seat, kind))
                self.rebuild(time.time())
        return {"outcome": "ok", "text": "Cleared the pending %s on seat %s." % (CREDIT_KINDS[kind].lower(), seat)} if had else \
            {"outcome": "error", "text": "Seat %s has no pending %s to clear." % (seat, CREDIT_KINDS[kind].lower())}


def probe_claude():
    """The one live Claude read: the rotator's own --status, with no console window."""
    script = os.path.join(HERE, "claude-cli-account.ps1")
    r = run_bounded(["pwsh", "-NoProfile", "-File", script, "--status"], stdin=subprocess.DEVNULL, timeout=180, creationflags=CHILD_FLAGS)
    return r.returncode


def make_handler(store, port):
    """The request handler over `store`, answering only on 127.0.0.1/localhost:`port` (a function of its own so the selftest can drive it)."""
    from http.server import BaseHTTPRequestHandler
    ctype = {"/icon.svg": ("icon.svg", "image/svg+xml"), "/icon-192.png": ("icon-192.png", "image/png"),
             "/icon-512.png": ("icon-512.png", "image/png")}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass                                   # pythonw has no stderr

        def send(self, code, body=b"", ct="text/plain; charset=utf-8", headers=()):
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def js(self, code, obj, headers=()):
            self.send(code, json.dumps(finite(obj), separators=(",", ":")), "application/json", headers)

        def do_GET(self):
            if not host_ok(self.headers.get("Host"), port):
                return self.send(403, "forbidden")
            path = self.path.split("?")[0]
            if dashboard_settings and dashboard_settings.owns(path):
                return dashboard_settings.serve(self, "GET", store, applog, lambda: CHILD_FLAGS)
            if path in ("/", "/dashboard"):                       # /dashboard: the app window, so its taskbar identity is not shared with other local apps (usage-app-install.ps1)
                return self.send(200, page_html(store.blob), "text/html; charset=utf-8")
            if path == "/api/data":
                return self.js(200, store.blob or {}, (("X-Server-Pid", str(os.getpid())),))      # which process answered (usage-app-install.ps1 compares it with the pid in .server-pid-<port>)
            if path == "/api/switch":                    # the page polls this while a switch outlives its POST
                what, since, last = store.switch_state      # one read: a consistent set
                return self.js(200, {"running": what is not None, "what": what, "since": since, "result": last})
            if path == "/manifest.webmanifest":
                return self.send(200, json.dumps(manifest()), "application/manifest+json")
            if path in ctype:
                try:
                    with open(os.path.join(ICONS, ctype[path][0]), "rb") as fh:
                        return self.send(200, fh.read(), ctype[path][1])
                except OSError:
                    pass
            self.send(404, "not found")

        def grab(self):
            """The exclusive actions' lock: refused while a provider is being refreshed too (refresh() looks at this lock after taking its own)."""
            if not store.refreshing.acquire(blocking=False):
                return False
            if store.refresh_running():
                store.refreshing.release()
                return False
            return True

        def refuse(self, code, msg):
            """Read a small request body before refusing: replying unread lets Windows abort the connection before the client sees the code."""
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if 0 < n <= 1024:
                    self.rfile.read(n)
            except (ValueError, OSError):
                pass
            return self.send(code, msg)

        def do_POST(self):
            if not host_ok(self.headers.get("Host"), port):
                return self.refuse(403, "forbidden")
            path = self.path.split("?")[0]
            if dashboard_settings and dashboard_settings.owns(path):
                return dashboard_settings.serve(self, "POST", store, applog, lambda: CHILD_FLAGS)
            if path not in ("/api/refresh", "/api/codex-reset", "/api/codex-reset-clear", "/api/claude-reset", "/api/claude-reset-clear", "/api/switch", "/api/update"):
                return self.refuse(404, "not found")
            if self.headers.get("X-Quota-App") != "1":
                return self.refuse(403, "forbidden")
            if path == "/api/codex-reset":
                return self.codex_reset()
            if path == "/api/codex-reset-clear":
                return self.codex_reset_clear()
            if path == "/api/claude-reset":
                return self.claude_reset()
            if path == "/api/claude-reset-clear":
                return self.claude_reset_clear()
            if path == "/api/switch":
                return self.switch()
            if path == "/api/update":
                return self.update()
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if 0 < n <= 1024 else {}
                pid = body.get("provider") if isinstance(body, dict) else None
            except (ValueError, AttributeError):
                return self.js(400, {"error": "bad request"})
            if pid is not None and (not isinstance(pid, str) or pid not in PROVIDERS):        # {"provider": "<id>"} refreshes that one provider; no body refreshes every one
                return self.js(400, {"error": "unknown provider"})
            try:
                r = store.refresh([pid] if pid is not None else list(PROVIDERS))
                if r is None:
                    return self.send(409, "a refresh is already running")
                blob, note, handed = r
                if handed:
                    return self.js(202, dict(blob, refreshNote=CODEX_STILL))
                self.js(200, dict(blob, refreshNote=note) if note else blob)
            except Exception as e:   # shortcut: broad catch so one bad request never kills the server thread
                applog("refresh error: %s: %s" % (type(e).__name__, e))
                self.js(500, {"error": type(e).__name__})

        def update(self):
            """Install what GitHub has now, then restart: the answer is sent first, and the page reloads itself when the new server's build id arrives."""
            self.refuse_body()
            try:
                res = store.update(delay=1.0)
                self.js({"ok": 200, "none": 200, "busy": 409}.get(res["outcome"], 500), dict(res, waitS=restart_wait_s()))
            except Exception as e:   # shortcut: same broad catch as refresh
                applog("update error: %s: %s" % (type(e).__name__, e))
                self.js(500, {"outcome": "error", "text": "The update did not run: %s." % type(e).__name__, "restart": False})

        def refuse_body(self):
            """Read (and drop) a small request body, so the connection is not reset under the client."""
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if 0 < n <= 1024:
                    self.rfile.read(n)
            except (ValueError, OSError):
                pass

        def codex_reset(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
                seat = json.loads(self.rfile.read(n)).get("seat") if 0 < n <= 1024 else None
            except (ValueError, AttributeError):
                seat = None
            script = redeem_script()
            if not script:
                return self.js(404, {"outcome": "error", "text": "The reset script was not found on this PC."})
            if not valid_seat(seat, codex_homes()):
                return self.js(400, {"outcome": "error", "text": "Unknown Codex seat."})
            if not self.grab():
                return self.js(409, {"outcome": "error", "text": "A refresh is running; try again in a minute."})
            handed = False
            try:
                res = store.codex_reset(seat, script)
                handed = res["outcome"] == "running"            # the script outlived the wait: its thread now holds the lock
                self.js(202 if handed else 200, res)
            except PcacheError as e:                 # the provider cache cannot be read: the message says what to do
                applog("codex reset error: %s" % e)
                self.js(500, {"outcome": "error", "text": str(e)})
            except Exception as e:   # shortcut: same broad catch as refresh
                applog("codex reset error: %s: %s" % (type(e).__name__, e))
                self.js(500, {"outcome": "error", "text": "The reset did not go through: %s." % type(e).__name__})
            finally:
                if not handed:
                    store.refreshing.release()

        def codex_reset_clear(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
                b = json.loads(self.rfile.read(n)) if 0 < n <= 1024 else {}
                seat, rid = b.get("seat"), b.get("requestId")
            except (ValueError, AttributeError):
                seat = rid = None
            if not valid_seat(seat, codex_homes()) or not (rid is None or isinstance(rid, str)):
                return self.js(400, {"outcome": "error", "text": "Unknown Codex seat."})
            if not self.grab():
                return self.js(409, {"outcome": "error", "text": "Another action is running; try again in a minute."})
            try:
                self.js(200, store.codex_reset_clear(seat, rid))
            except PcacheError as e:                 # the provider cache cannot be read: the message says what to do
                applog("codex reset clear error: %s" % e)
                self.js(500, {"outcome": "error", "text": str(e)})
            except Exception as e:   # shortcut: same broad catch as refresh
                applog("codex reset clear error: %s: %s" % (type(e).__name__, e))
                self.js(500, {"outcome": "error", "text": "Could not clear it: %s." % type(e).__name__})
            finally:
                store.refreshing.release()

        def claude_reset(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
                b = json.loads(self.rfile.read(n)) if 0 < n <= 1024 else {}
                seat, kind, rid = b.get("seat"), b.get("kind"), b.get("requestId") if b.get("resend") is True else None
            except (ValueError, AttributeError):
                seat = kind = rid = None
            if not credits_enabled():
                return self.js(404, {"outcome": "error", "text": "Claude resets are switched off on this PC (claudeResetCredits in rotator.local.json)."})
            if not valid_claude_seat(seat, token_seats()) or not isinstance(kind, str) or kind not in RESET_KINDS or (b.get("resend") is True and not isinstance(rid, str)):
                return self.js(400, {"outcome": "error", "text": "Unknown Claude seat or reset kind."})
            if not self.grab():
                return self.js(409, {"outcome": "error", "text": "A refresh or another reset is running; try again in a minute."})
            try:
                self.js(200, store.claude_reset(seat, kind, resend_rid=rid) if rid is not None else store.claude_reset(seat, kind))
            except PcacheError as e:                 # the provider cache cannot be read: the message says what to do
                applog("claude reset error: %s" % e)
                self.js(500, {"outcome": "error", "text": str(e)})
            except Exception as e:   # shortcut: same broad catch as refresh
                applog("claude reset error: %s: %s" % (type(e).__name__, e))
                self.js(500, {"outcome": "error", "text": "The reset did not go through: %s." % type(e).__name__})
            finally:
                store.refreshing.release()

        def claude_reset_clear(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
                b = json.loads(self.rfile.read(n)) if 0 < n <= 1024 else {}
                seat, kind, rid = b.get("seat"), b.get("kind"), b.get("requestId")
            except (ValueError, AttributeError):
                seat = kind = rid = None
            if not valid_claude_seat(seat, token_seats()) or not isinstance(kind, str) or kind not in RESET_KINDS or not isinstance(rid, str):
                return self.js(400, {"outcome": "error", "text": "Unknown Claude seat or reset kind."})
            if not self.grab():
                return self.js(409, {"outcome": "error", "text": "Another action is running; try again in a minute."})
            try:
                self.js(200, store.claude_reset_clear(seat, kind, rid))
            except PcacheError as e:                 # the provider cache cannot be read: the message says what to do
                applog("claude reset clear error: %s" % e)
                self.js(500, {"outcome": "error", "text": str(e)})
            except Exception as e:   # shortcut: same broad catch as refresh
                applog("claude reset clear error: %s: %s" % (type(e).__name__, e))
                self.js(500, {"outcome": "error", "text": "Could not clear it: %s." % type(e).__name__})
            finally:
                store.refreshing.release()

        def switch(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
                b = json.loads(self.rfile.read(n)) if 0 < n <= 1024 else None
            except (ValueError, AttributeError):
                b = None
            ok = switch_check(b, switch_targets())
            if not ok:
                return self.js(400, {"outcome": "error", "text": "Unknown provider, role or seat."})
            if not self.grab():
                return self.js(409, {"outcome": "error", "text": "Another action is running; try again in a minute."})
            handed = False
            try:
                res = store.switch(*ok)
                handed = res["outcome"] == "running"            # the rotator outlived the wait: its waiter thread now holds the lock
                self.js(202 if handed else 200, res)       # res names its switch (since), set by Store.switch
            except Exception as e:   # shortcut: same broad catch as refresh
                applog("switch error: %s: %s" % (type(e).__name__, e))
                self.js(500, {"outcome": "error", "text": "The switch did not run: %s." % type(e).__name__})
            finally:
                if not handed:
                    store.refreshing.release()

    return H


class NoReuseHTTPServer(http.server.ThreadingHTTPServer):
    """On Windows the SO_REUSEADDR that http.server sets lets a second server bind a port that is still being listened on, so the --wait-port retry never waited and two servers
    could run at once; without it the bind fails while the port is in use, which is what the retry loop expects. (SO_EXCLUSIVEADDRUSE is not used: it can keep the port
    unusable for minutes after the old server closes.)"""
    allow_reuse_address = False


def server_class(os_name=os.name):
    """The HTTP server class serve() binds with: NoReuseHTTPServer on Windows (see it), the stock threading one elsewhere."""
    return NoReuseHTTPServer if os_name == "nt" else http.server.ThreadingHTTPServer


def ensure_icons():
    """Build the icons when icon-512.png (the last one written) is missing. A folder that cannot be written is logged and the server starts without them: an icon never stops it."""
    if not os.path.isfile(os.path.join(ICONS, "icon-512.png")):
        try:
            make_icons()
        except OSError as e:
            applog("cannot write the icons to %s: %s: %s" % (ICONS, type(e).__name__, e))


def serve(port, wait=0, ready_file=None):
    """The app. `wait` (--wait-port): keep trying for the port that many seconds, for a server started to take over from the one that is shutting down. `ready_file` (--ready-file):
    written once the Store and icons are built, just before the bind loop, so the server being replaced knows this one is up."""
    note = raise_priority()
    if note:
        applog(note)
    sweep_stale(STATE, ".server-ready-")      # a ready file left by a server that was ended mid-restart
    store = Store()
    H = make_handler(store, port)

    def sampler():
        while True:
            for step in (store.drift_check, store.auto_update, store.credits_tick, lambda now: store.take()):      # each on its own: one failing (a provider cache that cannot be read) must not stop the others
                try:
                    step(time.time())
                except Exception as e:   # shortcut: same, the loop must keep sampling
                    applog("sample error: %s: %s" % (type(e).__name__, e))
            time.sleep(SAMPLE_EVERY)

    ensure_icons()
    if ready_file:
        try:
            write_ready(ready_file)
        except OSError as e:
            applog("cannot write the ready file %s: %s" % (ready_file, e))        # the old server then times out and keeps itself
    end = time.time() + wait
    while True:
        try:
            srv = server_class()(("127.0.0.1", port), H)
            break
        except OSError as e:
            if time.time() >= end:
                applog("cannot listen on 127.0.0.1:%d (%s)" % (port, e))
                return 1
            time.sleep(0.5)

    def restart():
        """Swap this server for a new one running the files now on disk -> False when it cannot (this server then carries on). The new one is started FIRST and told a ready file
        (--ready-file) to write once its Store and icons are built, just before it binds. This server waits up to RESTART_READY_WAIT s for that file: if the new one ends first (an update
        that does not even load or build) or the time runs out (it is then ended), this server stays up; only when the file appears does this one let go of the port and exit, and the new one
        takes it over (--wait-port). It is detached from this process and asks to be broken away from the task's job object (popen_detached); whether it then survives the task run ending has not
        been checked on Windows.
        shortcut: the replacement is not a child of the scheduled task, so Task Scheduler's own Stop does not stop it; Task Manager does, and so does the next logon. usage-app-install.ps1 (also -Uninstall) stops it by its command line (usage-history.py --serve --port N); .server-pid-<port> is only what it checks the new task's server against after it starts."""
        with store.lock:                # the sampler is not in the middle of a save
            ready = os.path.join(STATE, ".server-ready-%d" % os.getpid())
            argv = new_server_argv(ready_file=ready)
            try:
                os.remove(ready)
            except OSError:
                pass
            try:
                kid = popen_detached(argv)
            except OSError as e:
                applog("update: could not start the new server: %s" % e)
                store.restart_why = "the new server could not be started"
                return False
            res = wait_ready(kid.poll, lambda: os.path.exists(ready), RESTART_READY_WAIT)
            try:
                os.remove(ready)
            except OSError:
                pass
            if res == "exited":
                applog("update: the new server stopped before it was ready (exit %s); keeping this one" % kid.returncode)
                store.restart_why = "%s (exit %s)" % (RESTART_EXITED, kid.returncode)
                return False
            if res == "timeout":
                applog("update: the new server was not ready in %d s; stopping it and keeping this one" % RESTART_READY_WAIT)
                store.restart_why = "%s %d s" % (RESTART_NOT_READY, RESTART_READY_WAIT)
                try:
                    kid.terminate()
                except OSError as e:
                    applog("update: could not stop the new server: %s" % e)
                try:
                    os.remove(ready)      # it may have written the file between the check and the stop
                except OSError:
                    pass
                return False
            applog("update: restarting (new server pid %s)" % kid.pid)
            srv.shutdown()
            srv.server_close()
            os._exit(0)
    store.restart = restart
    write_server_pid(port)      # after the bind: whoever reads it finds the process that owns the port
    clear_update_hold()      # this server is up: if it runs the code an earlier update could not start, that code starts after all
    threading.Thread(target=sampler, daemon=True).start()
    applog("serving on 127.0.0.1:%d" % port)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        clear_server_pid(port)      # a restart too gets here (srv.shutdown() lets serve_forever return before restart() reaches os._exit): the record is removed only while it is still this process's, so a replacement's, written once it has bound, is left alone


# ---------------------------------------------------------------- icons (pure python, no PIL)

BG, ORANGE, TRACK = (23, 20, 18), (251, 146, 60), (41, 37, 36)


def icon_pixels(size):
    """RGBA rows: a rounded dark square with an orange ring gauge about 3/4 full, 2x2 supersampled."""
    rows, c, rad = [], size / 2, size * 0.2
    r_out, r_in = size * 0.34, size * 0.24
    sub = (0.25, 0.75)
    for y in range(size):
        row = bytearray()
        for x in range(size):
            acc = [0, 0, 0, 0]
            for oy in sub:
                for ox in sub:
                    px, py = x + ox, y + oy
                    qx, qy = abs(px - c) - (c - rad), abs(py - c) - (c - rad)
                    if math.hypot(max(qx, 0), max(qy, 0)) > rad:
                        continue                    # outside the rounded corner
                    col = BG
                    dx, dy = px - c, py - c
                    if r_in <= math.hypot(dx, dy) <= r_out:
                        col = ORANGE if math.atan2(dx, -dy) % (2 * math.pi) < 1.5 * math.pi else TRACK
                    acc[0] += col[0]; acc[1] += col[1]; acc[2] += col[2]; acc[3] += 255
            n = acc[3] // 255
            row += bytes((acc[0] // n, acc[1] // n, acc[2] // n, acc[3] // 4)) if n else b"\0\0\0\0"
        rows.append(bytes(row))
    return rows


def png(size):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    raw = b"".join(b"\0" + r for r in icon_pixels(size))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def ico(png_bytes):
    """A one-image .ico holding a 256 px PNG (width/height 0 means 256)."""
    return struct.pack("<HHH", 0, 1, 1) + struct.pack("<BBBBHHII", 0, 0, 0, 0, 1, 32, len(png_bytes), 22) + png_bytes


SVG = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><rect width="512" height="512" rx="102" fill="#171412"/>'
       '<circle cx="256" cy="256" r="148" fill="none" stroke="#292524" stroke-width="51"/>'
       '<path d="M256 108 A148 148 0 1 1 108 256" fill="none" stroke="#fb923c" stroke-width="51"/></svg>')


def make_icons():
    """Each icon goes to a temp file in the same folder and is moved into place, so a server ended mid-build leaves no truncated icon. icon-512.png is last: serve() builds the set
    again while it is missing."""
    os.makedirs(ICONS, exist_ok=True)
    sweep_stale(ICONS, ".icon-tmp-")
    for name, data in (("icon-192.png", png(192)), ("icon.ico", ico(png(256))), ("icon.svg", SVG.encode("utf-8")), ("icon-512.png", png(512))):
        fd, tmp = tempfile.mkstemp(dir=ICONS, prefix=".icon-tmp-")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp, os.path.join(ICONS, name))
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
    say("icons written to " + ICONS)


# ---------------------------------------------------------------- selftest

def tpl_idle():
    """The page template's idle-card text (the chip and the panel)."""
    return "".join(re.findall(r"l\.idle \? '—'|<span class=\"big\">—</span>", open(os.path.join(HERE, "usage-dashboard.template.html"), encoding="utf-8").read()))


def muse_loader_selftest():
    from pathlib import Path
    from unittest.mock import patch

    # Pause a cold helper load, then let two reads overlap without serializing the provider calls.
    # A server restart must not see the helper as argv[0], even during the load.
    argv, restart = sys.argv[:], new_server_argv()
    getenv = os.getenv
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, XDG_CONFIG_HOME=tmp):      # never the real Muse login
        path = Path(tmp) / "fake_muse.py"
        path.write_text("import os\nos.getenv('_usage_history_muse_test_', __name__)\n"
                        "def collect_usage(exe, timeout, *, run):\n"
                        "    return run([exe], timeout=timeout)\n", encoding="utf-8")
        for order in ((0, 1), (1, 0)):
            loading, load_done, second = threading.Event(), threading.Event(), threading.Event()
            reading, read_done = ([threading.Event(), threading.Event()] for _ in range(2))
            loaded, results, started = [], [None, None], []

            def on_load(key, default=None):
                if key != "_usage_history_muse_test_":
                    return getenv(key, default)
                loaded.append((sys.argv[:], default in sys.modules))
                loading.set()
                assert load_done.wait(10), "test did not release the helper load"

            def which(name):
                if threading.current_thread() is threads[1]:
                    second.set()
                return str(path)

            def run(argv, *, timeout, creationflags):
                i = threads.index(threading.current_thread())
                assert timeout == 30 and creationflags == CHILD_FLAGS
                reading[i].set()
                assert read_done[i].wait(10), "test did not release the provider read"
                return 0, {"ok": True, "weekly_used_percent": 30 + i * 10}

            def fetch(i):
                try:
                    results[i] = fetch_muse(1793948473)
                except Exception as e:
                    results[i] = e

            threads = [threading.Thread(target=fetch, args=(i,), daemon=True) for i in range(2)]
            with patch.object(os, "getenv", on_load), patch.object(shutil, "which", which), \
                    patch.dict(globals(), MUSE_SCRIPT=str(path), _muse_helper=None, run_bounded=run):
                try:
                    threads[0].start()
                    started.append(threads[0])
                    assert loading.wait(10), results
                    threads[1].start()
                    started.append(threads[1])
                    assert second.wait(10), results
                    assert sys.argv == argv and new_server_argv() == restart, "Muse load changed the server restart command"
                    load_done.set()
                    assert all(e.wait(10) for e in reading), results
                    for i in order:
                        read_done[i].set()
                        threads[i].join(10)
                        assert not threads[i].is_alive(), results
                    assert loaded == [(argv, False)], loaded
                    assert sys.argv == argv and new_server_argv() == restart
                    assert all(isinstance(r, tuple) for r in results), results
                    assert [r[0]["w"] for r in results] == [0.3, 0.4], results
                finally:
                    load_done.set()
                    for e in read_done:
                        e.set()
                    for t in started:
                        t.join(10)


def muse_selftest():
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    from pathlib import Path
    from unittest.mock import patch
    from muse_usage_for_dashboard import parse_usage

    # Sanitized Muse Code 1.4.14 reading from Orca PR 38907.
    fixture = json.dumps({"schemaVersion": 1, "allowance": {
        "tier": "Muse Code Everyday Usage",
        "window": {"usedPercent": 9, "resetsAtMs": 1793961242000},
        "weekly": {"usedPercent": 3, "resetsAtMs": 1794182400000},
        "asOfMs": 1793948472512, "source": "mint",
    }, "reason": None, "hint": None})
    now = 1793948473
    calls = []
    version = "Muse launcher notice\nMuse Code 1.4.14 (1.4.14-R7309.1)\n"
    version_code = 0
    reading = "Muse launcher notice\n" + fixture + "\nWeekly: 95% used"
    usage_code = 0
    guards = {"MUSE_NO_AUTO_UPDATE": "1", "MUSE_LOGIN": "0", "MUSE_LAUNCHER_INSTALL": "0",
              "MUSE_INTERNAL_UPDATE": "0"}

    def run(argv, *, env, text, stdin, timeout, creationflags):
        assert {key: env.get(key) for key in guards} == guards, env.keys()
        assert text and stdin == subprocess.DEVNULL and creationflags == CHILD_FLAGS
        assert argv[0] == str(exe), argv
        calls.append(argv[1:])
        if argv[1:] == ["--version"]:
            assert timeout == 20
            return subprocess.CompletedProcess(argv, version_code, version, "")
        assert argv[1:] == ["usage", "--json"] and timeout == 30, argv
        return subprocess.CompletedProcess(argv, usage_code, reading, "Weekly: 95% used")

    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, XDG_CONFIG_HOME=tmp):      # never the real Muse login
        assert muse_email() is None                                         # no login file
        login = Path(tmp) / "muse" / "auth.json"
        login.parent.mkdir()
        for bad in ('[]', '{"providers": {}}', '{"providers": {"meta": {"user_email": 5}}}', 'x'):
            login.write_text(bad, encoding="utf-8")
            assert muse_email() is None, bad
        login.write_text('{"providers": {"meta": {"user_email": "muse@example.com"}}}', encoding="utf-8")
        exe = Path(tmp) / "muse.cmd"
        exe.touch()
        marker = exe.with_name(".muse-version")
        marker.write_text(version, encoding="utf-8")
        with patch.object(shutil, "which", return_value=str(exe)), patch.dict(globals(), run_bounded=run):
            with patch.object(time, "time", return_value=now):
                seat, email = fetch_muse(now)
            assert email == "muse@example.com" and seat == {
                "ts": now, "s": 0.09, "sr": 1793961242, "w": 0.03, "wr": 1794182400,
                "plan": "Muse Code Everyday Usage",
            }, seat
            panel = build([{"t": now, "muse": {"muse": seat}}], now)["providers"][0]
            bars = [(lim["label"], lim["seats"][0]["used"], lim["seats"][0]["reset"]) for lim in panel["limits"]]
            assert bars == [("5-hour", 0.09, 1793961242), ("Weekly", 0.03, 1794182400)], bars

            usage_code = 1  # even a parseable stdout reading from a failed run is unavailable
            failed, _ = fetch_muse(now + 1)
            assert not failed["ok"] and "exited with code 1" in failed["note"], failed
            assert calls == [["--version"], ["usage", "--json"], ["usage", "--json"]], calls

            with patch.dict(globals(), MUSE_SCRIPT=str(exe) + ".missing"):
                assert "missing" in fetch_muse(now)[0]["note"]
            with patch.dict(globals(), run_bounded=lambda *a, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired("muse", 30))):
                assert "timed out" in fetch_muse(now)[0]["note"]
            reading, usage_code = "{bad json", 0
            assert fetch_muse(now)[0]["ok"] is False
            reading = '{"allowance":null,"reason":"not_logged_in"}'
            assert fetch_muse(now) == ({"ok": False, "note": MUSE_SIGNED_OUT}, None)      # signed out: no address, whatever the file still says
            calls.clear()
            version = "Muse Code 1.4.12"
            marker.write_text(version, encoding="utf-8")
            old, _ = fetch_muse(now + 2)
            assert not old["ok"] and "Update Muse to see its usage" in old["note"], old
            assert fetch_muse(now + 3) == (old, "muse@example.com") and calls == [["--version"]], calls

            calls.clear()
            version = "Muse Code 1.4.13"
            marker.write_text(version, encoding="utf-8")
            reading, usage_code = "Window: 40% used, resets in 46m", 0
            with patch.object(time, "time", return_value=now + 21):
                text_seat, _ = fetch_muse(now + 4)
            assert text_seat["s"] == 0.4 and text_seat["sr"] == now + 21 + 2760 and "w" not in text_seat, text_seat
            assert calls == [["--version"], ["usage", "--json"]], calls

            calls.clear()
            marker.unlink()  # an untracked shim must probe again and fail closed
            for version, version_code in (
                ("Other tool 9.9.9", 0),
                ("Muse Code 1.4.25", 1),
                ("Muse Code 1.4.12\nMuse Code 1.4.25", 0),
            ):
                unavailable, _ = fetch_muse(now + 5)
                assert not unavailable["ok"] and "verify" in unavailable["note"], unavailable
            assert calls == [["--version"]] * 3, calls

    for raw in ('null', fixture + "\n" + fixture,
                '{"schemaVersion": 2, "allowance": {"weekly": {"usedPercent": 99}}}'):
        result = parse_usage(raw)
        assert result["source"] == "muse usage --json" and result["raw"] == raw, result
        assert muse_seat(result, now)["ok"] is False, result
    hint = "Weekly: 99% used\n" + "x" * 160
    diagnostic = parse_usage(json.dumps({"allowance": None, "reason": "not_logged_in", "hint": hint}))
    unavailable = muse_seat(diagnostic, now)
    expected_note = "Muse usage unavailable. not_logged_in " + hint.replace("\n", " ")[:150]
    assert unavailable == {"ok": False, "note": expected_note}, unavailable
    partial = parse_usage('{"allowance": {"tier": false, "window": {"usedPercent": 0, "resetsAtMs": true}, '
                          '"weekly": {"usedPercent": "95", "resetsAtMs": 1794182400000}}}')
    assert partial["weekly_used_percent"] is None and partial["weekly_resets_at_ms"] == 1794182400000, partial
    seat = muse_seat(partial, now)
    assert seat["s"] == 0 and all(k not in seat for k in ("w", "wr", "sr", "plan")), seat


def selftest():
    nr_h = __import__("http.server").server.BaseHTTPRequestHandler
    a_srv = NoReuseHTTPServer(("127.0.0.1", 0), nr_h)                                               # a second server on a port already listened on must fail to bind
    try:
        try:
            NoReuseHTTPServer(("127.0.0.1", a_srv.server_address[1]), nr_h).server_close()
            raise AssertionError("a second server bound a port that is in use")
        except OSError:
            pass
    finally:
        a_srv.server_close()
    assert server_class("nt") is NoReuseHTTPServer and server_class("posix") is __import__("http.server").server.ThreadingHTTPServer       # Windows must not reuse a port that is in use; serve() binds with this choice
    assert "server_class()(" in __import__("inspect").getsource(serve) and "ensure_icons()" in __import__("inspect").getsource(serve)                                  # serve() binds with server_class(), the choice just checked, not a hard-wired class
    globals()["APP_SEATS"] = os.path.join(__import__("tempfile").gettempdir(), "no-such-app-seats-%d" % os.getpid())     # never a real saved app login
    ic_ = __import__("tempfile").mkdtemp()                                                                  # the icons are written whole or not at all: no temp file is left, and a failed write leaves the old icon
    keep_ic_, keep_say_ = ICONS, say
    globals().update(ICONS=os.path.join(ic_, "usage-app"), say=lambda *a, **k: None)
    try:
        make_icons()
        assert sorted(os.listdir(ICONS)) == ["icon-192.png", "icon-512.png", "icon.ico", "icon.svg"] and os.path.getsize(os.path.join(ICONS, "icon-512.png")) > 0, os.listdir(ICONS)
        with open(os.path.join(ICONS, "icon.svg"), "wb") as fh_:
            fh_.write(b"old")
        real_replace_ = os.replace
        os.replace = lambda *a: (_ for _ in ()).throw(OSError("no"))
        try:
            make_icons()
            raise AssertionError("a failed move was ignored")
        except OSError:
            pass
        finally:
            os.replace = real_replace_
        assert sorted(os.listdir(ICONS)) == ["icon-192.png", "icon-512.png", "icon.ico", "icon.svg"] and open(os.path.join(ICONS, "icon.svg"), "rb").read() == b"old"
        # serve() builds the icons through ensure_icons: a folder that cannot be written is logged and the server goes on; present icons are not rebuilt
        keep_mk_, keep_al_, logged_, built_ = make_icons, applog, [], []
        globals().update(applog=logged_.append, make_icons=lambda: built_.append(1))
        try:
            ensure_icons()
            assert built_ == []                                                                              # icon-512.png is there: nothing to build
            os.remove(os.path.join(ICONS, "icon-512.png"))
            ensure_icons()
            assert built_ == [1] and logged_ == []
            globals()["make_icons"] = lambda: (_ for _ in ()).throw(OSError("read-only folder"))
            ensure_icons()                                                                                   # must not raise
            assert len(logged_) == 1 and "cannot write the icons" in logged_[0] and "read-only folder" in logged_[0], logged_
        finally:
            globals().update(make_icons=keep_mk_, applog=keep_al_)
    finally:
        globals().update(ICONS=keep_ic_, say=keep_say_)
        shutil.rmtree(ic_, ignore_errors=True)
    T, R = 1_800_000_000, 1_800_000_000 + 3 * 86400

    def rec(t, **seats):
        return {"t": t, "s": {k: {"w": v[0], "wr": v[1]} for k, v in seats.items()}}

    g = [{"t": T, "grok": {"grok": {"ts": T, "w": 0.2}}}, {"t": T + 300, "grok": {"grok": {"ok": False, "note": "expired"}}}]
    lg = latest_of(g, "grok")["grok"]["grok"]
    assert lg["w"] == 0.2 and lg["note"] == "expired" and g[1]["grok"]["grok"].get("w") is None, lg   # last good kept, history untouched
    le_ = [{"t": T, "s": {"A": {"ts": T, "w": 0.4}}}, {"t": T + 300, "s": {}}]                       # the last Claude seat was removed
    assert latest_of(le_, "claude")["s"] == {} and latest_of(le_, "claude")["t"] == T + 300, latest_of(le_, "claude")
    assert not any(a.get("w") for pv in build(le_, T + 600, {}, False, {})["providers"] for a in pv.get("accounts", []))   # the removed seat is no longer shown
    assert build(le_[:1], T + 600, {}, False, {})["providers"]                                          # (while it was there, it was)
    assert latest_of(le_[:1] + [{"t": T + 300, "codex": {"X": {"ts": T, "w": 0.1}}}], "claude")["s"]["A"]["w"] == 0.4   # a record without the key is not a snapshot of it
    h = [rec(T, A=(0.10, R), B=(0.5, R)), rec(T + 3600, A=(0.20, R), B=(0.5, R))]
    assert abs(burn(h, "w", 3, T + 3600) - 10) < 1e-9
    h = [rec(T, A=(0.90, R)), rec(T + 3600, A=(0.05, R + WEEK))]          # weekly reset in between
    assert abs(burn(h, "w", 3, T + 3600) - 5) < 1e-9
    assert burn(h[:1], "w", 3, T) is None
    assert burn(h, "w", 3, T + 100) is None                                # records after `now` are not used
    assert util_at({"w": 0.7, "wr": R}, "w", R + 1) == 0.0                 # stale reading past its reset
    assert remaining(rec(T, A=(0.25, R), B=(1.0, R)), "w") == (75.0, 2)
    # a failed read must not drop its seat from the graph or the burn: two seats at 50 % used, B failed in the middle record, then B at 60 %
    def gs(t, u, **kw):
        return dict({"w": u, "wr": R, "ts": t}, **kw)
    fh = [{"t": T, "s": {"A": gs(T, 0.5), "B": gs(T, 0.5)}},
          {"t": T + 3600, "s": {"A": gs(T + 3600, 0.5), "B": {"ok": False, "note": "no usable reading"}}},
          {"t": T + 7200, "s": {"A": gs(T + 7200, 0.5), "B": gs(T + 7200, 0.6)}}]
    cg = carry_good(fh, "claude")
    assert fh[1]["s"]["B"] == {"ok": False, "note": "no usable reading"} and cg[0] is fh[0] and cg[1]["s"]["B"] == fh[0]["s"]["B"] and cg[2] is fh[2]       # stored history untouched, only the failed record copied
    assert carry_good([fh[1]], "claude")[0] is fh[1]                         # no good reading before it: left as it is
    fl = build(fh, T + 7200, {}, False)["providers"][0]["limits"][0]
    assert [x[1] for x in fl["hist"]] == [100.0, 100.0, 90.0] and fl["now"] == 90.0, fl["hist"]          # the middle point equals its neighbours (not 50)
    assert abs(fl["burn"]["3"] - 5) < 1e-9, fl["burn"]                       # B's 10 % over 2 h survives the failed read between its two good ones
    # past CARRY_MAX the failed read is not carried: a 48 h outage's use must not land in the one step after recovery (it would read as a 16 %/h 3 h burn)
    lo_ = [{"t": T + i * 300, "s": {"A": gs(T + i * 300, 0.1)}} for i in range(144)] + [{"t": T + 43200 + i * 300, "s": {"A": {"ok": False, "note": "x"}}} for i in range(576)]         + [{"t": T + 216000 + i * 300, "s": {"A": gs(T + 216000 + i * 300, 0.6)}} for i in range(6)]
    clo_ = carry_good(lo_, "claude")
    assert clo_[144]["s"]["A"]["w"] == 0.1 and clo_[160] is lo_[160], clo_[160]          # carried within the hour, not after it
    assert (burn(clo_, "w", 3, lo_[-1]["t"]) or 0) < 1, burn(clo_, "w", 3, lo_[-1]["t"])
    # ... and the gap is a break for the rates the dashboard shows, not only for burn() on the raw history: records where every seat failed stay in the sequence the
    # builder runs rate and profile over, so the recovery reading is not joined to the last good one 47.5 h earlier (that read 1.1 %/h as the 3 h burn)
    lo_lim = build(lo_, lo_[-1]["t"], {}, False)["providers"][0]["limits"][0]
    # ... but only from the first measurement on: failed reads BEFORE any measurement are not a break, they are no history (else 3.3 h of them under 1 h at 1 %/h read 0.3 %/h)
    li_ = [{"t": T + i * 1200, "s": {"A": {"ok": False, "note": "x"}}} for i in range(10)] + [{"t": T + 12000 + i * 300, "s": {"A": gs(T + 12000 + i * 300, 0.1 + i * 300 / 3600 * 0.01)}} for i in range(13)]
    li_lim = build(li_, li_[-1]["t"], {}, False)["providers"][0]["limits"][0]
    assert li_lim["burn"]["3"] == 1.0 and li_lim["burn"]["24"] == 1.0, li_lim["burn"]
    assert lo_lim["burn"]["3"] == 0.0, lo_lim["burn"]                      # the 3 h span ends in the gap: its use is unplaced, so 0 (not 0.5 of a seat over 47.5 h)
    assert lo_lim["hist"][-1][1] == 40.0 and not any(T + 47000 < x[0] < T + 215000 for x in lo_lim["hist"]), lo_lim["hist"][-3:]       # the graph still holds only real (or carried) readings
    # profile: 20 h good at 1 %/h, 15 h failed (past carry), 10 h good at 1 %/h. Outage time is not covered time, and the 0.3 -> 0.6 jump is not spread over it
    def pg(t0, n, u0):
        return [{"t": T + t0 + i * 300, "s": {"A": gs(T + t0 + i * 300, u0 + i * 300 / 3600 * 0.01)}} for i in range(n)]
    pf_ = pg(0, 240, 0.1) + [{"t": T + 72000 + i * 300, "s": {"A": {"ok": False, "note": "x"}}} for i in range(180)] + pg(126000, 120, 0.6)
    assert abs(hour_profile(pf_, "w")[1] - 1.0) < 1e-6, hour_profile(pf_, "w")      # directly: covered hours burn 1 %/h (counting the outage as covered gives 0.67, bridging it 1.33)
    pf_lim = build(pf_, pf_[-1]["t"], {}, False)["providers"][0]["limits"][0]
    assert 0.9 < pf_lim["typical"] <= 1.0, pf_lim["typical"]                 # through the builder: only carry_good's one carried hour (use 0) dilutes it

    # banked resets: a cache with credits (sorted, those without an expiry left out), one without, a count above the list, an expired credit
    c = {"fetchedAt": 1793592327005, "primary": {"usedPercent": 13, "windowDurationMins": 10080, "resetsAt": 1794124925}, "secondary": None,
         "availableCount": 3, "credits": [{"title": "Full reset", "expiresAt": 1796166737}, {"title": "Full reset (Weekly + 5 hr)", "expiresAt": 1794009823}, {"title": "no expiry"}, "junk"]}
    seat = parse_codex(c)
    assert seat["banked"] == 3 and seat["bankedList"] == [{"title": "Full reset (Weekly + 5 hr)", "expiresAt": 1794009823}, {"title": "Full reset", "expiresAt": 1796166737}], seat
    assert "banked" not in parse_codex(dict(c, availableCount=None)) and "bankedList" not in parse_codex({k: v for k, v in c.items() if k != "availableCount"})
    assert parse_codex(dict(c, availableCount=0, credits=None))["bankedList"] == [] and parse_codex({"availableCount": 2, "credits": []}) is None
    bh = [{"t": 1794500000, "codex": {"A": dict(seat, ts=1794500000), "B": {"w": 0.1, "wr": 1794700000, "wp": WEEK, "ts": 1794500000}}},
          {"t": 1794500300, "codex": {"A": {"w": 0.2, "wr": 1794124925 + WEEK, "wp": WEEK, "ts": 1794500300}, "B": {"w": 0.1, "wr": 1794700000, "wp": WEEK, "ts": 1794500300}}}]       # newer, imported from a log: no credits
    ba = build(bh, 1794510000, {}, False, {})["providers"][0]["accounts"]
    assert ba[0]["banked"] == 2 and ba[0]["bankedList"] == [{"title": "Full reset", "expiresAt": 1796166737}], ba[0]    # the expired credit drops out of count and list
    assert "banked" not in ba[1]
    assert build([{"t": 1, "codex": {"A": dict(seat, banked=5, bankedList=seat["bankedList"][1:])}}], 1794510000, {}, False, {})["providers"][0]["accounts"][0]["banked"] == 5      # count above the list kept
    # codex cache: weekly only, then weekly + 5 hour, then nothing usable
    c = {"fetchedAt": 1793592327005, "primary": {"usedPercent": 13, "windowDurationMins": 10080, "resetsAt": 1794124925}, "secondary": None}
    seat = parse_codex(c)
    assert seat == {"ts": 1793592327, "w": 0.13, "wr": 1794124925, "wp": 604800}, seat
    c["primary"], c["secondary"] = ({"usedPercent": 40, "windowDurationMins": 300, "resetsAt": 5}, {"usedPercent": 7, "windowDurationMins": 10080, "resetsAt": 9})
    seat = parse_codex(c)
    assert seat["s"] == 0.4 and seat["sp"] == 18000 and seat["w"] == 0.07 and seat["wr"] == 9
    c["primary"], c["secondary"] = {"usedPercent": 1, "windowDurationMins": 60, "resetsAt": 5}, None
    assert parse_codex(c) is None                                       # an unknown window is ignored

    # read_codex: homes' own caches + the active login's, on a synthetic ~/.codex
    import tempfile
    def cx(ms, used, key=None, email=None):
        return {"fetchedAt": ms, "identityKey": key, "accountEmail": email,
                "primary": {"usedPercent": used, "windowDurationMins": 10080, "resetsAt": 9}, "secondary": None}
    def put(d, name, obj):
        os.makedirs(os.path.join(d, "cache-statusband-codex"), exist_ok=True)
        with open(os.path.join(d, "cache-statusband-codex", name), "w", encoding="utf-8") as fh:
            json.dump(obj, fh)
    with tempfile.TemporaryDirectory() as td:
        for lab in "ABCD":
            os.makedirs(os.path.join(td, "homes", lab))
            open(os.path.join(td, "homes", lab, "auth.json"), "w").close()          # an unreadable login: no address, not the cache's
        claim = __import__("base64").urlsafe_b64encode(json.dumps({"email": "B@x"}).encode()).decode().rstrip("=")
        with open(os.path.join(td, "homes", "B", "auth.json"), "w", encoding="utf-8") as fh:
            json.dump({"tokens": {"id_token": "h.%s.s" % claim}}, fh)
        for lab in "EF":
            os.makedirs(os.path.join(td, "homes", lab))                              # C: empty folders, no saved login
        put(os.path.join(td, "homes", "B"), "rate-limits-1.json", cx(2_000_000, 10, "seat:B", "b@x"))
        put(os.path.join(td, "homes", "D"), "rate-limits-1.json", cx(2_000_000, 20, None, "d@x"))
        put(td, "rate-limits.json", cx(1_000_000, 50, "seat:C", "c@x"))              # seat:X, X a home -> C
        put(td, "rate-limits-b.json", cx(3_000_000, 60, "seat:B", "b@x"))            # newer than B's own -> wins
        put(td, "rate-limits-d.json", cx(4_000_000, 70, "other", "d@x"))             # email match -> D, newer -> wins
        put(td, "rate-limits-c2.json", cx(500_000, 99, "seat:C", "c@x"))            # older than C's other reading -> loses
        put(td, "rate-limits-z.json", cx(9_000_000, 80, "seat:Z", "z@x"))            # unknown seat and email -> skipped
        put(td, "rate-limits-f.json", cx(5_000_000, 30, "seat:F", "f@x"))            # no auth.json but a reading -> shown
        from unittest.mock import patch
        if HERE not in sys.path:
            sys.path.insert(0, HERE)      # python -I leaves the script's folder off the path
        with patch.dict(globals(), dashboard_settings=__import__("dashboard_settings")):
            seats, em = read_codex(td)
    assert list(seats) == ["A", "B", "C", "D", "E", "F"] and seats["A"] == {"ok": False, "note": "no usage cached yet"}, seats
    assert seats["E"] == {"ok": False, "note": "no saved login on this PC"} and seats["F"]["w"] == 0.3, seats      # C
    assert seats["B"]["w"] == 0.6 and seats["C"]["w"] == 0.5 and seats["D"]["w"] == 0.7, seats
    assert em == {"B": "B@x"}, em      # the login there now (its caches say b@x: the same account), never a cache's address (c@x, d@x, f@x)

    # a home signed in to another account: usage that names the old one is not shown for it, and goes to the home that has the old one now
    with tempfile.TemporaryDirectory() as td, patch.dict(globals(), dashboard_settings=__import__("dashboard_settings")):
        for lab, mail in (("A", "new@x"), ("B", "old@x")):
            os.makedirs(os.path.join(td, "homes", lab))
            claim = __import__("base64").urlsafe_b64encode(json.dumps({"email": mail}).encode()).decode().rstrip("=")
            with open(os.path.join(td, "homes", lab, "auth.json"), "w", encoding="utf-8") as fh:
                json.dump({"tokens": {"id_token": "h.%s.s" % claim}}, fh)
        put(os.path.join(td, "homes", "A"), "rate-limits-1.json", cx(1_000_000, 90, "x", "old@x"))
        seats, em = read_codex(td)
        assert seats["A"] == {"ok": False, "note": "no usage cached yet"} and seats["B"]["w"] == 0.9 and em == {"A": "new@x", "B": "old@x"}, (seats, em)
        sk_ = []
        read_codex(td, sk_)
        assert [x[0] for x in sk_] == ["B"], sk_                  # nor do the logs learn the old account's reset as this home's

    # through sample(), the log import and the page: after a login to another account, nothing of the account before it comes back under the new address
    def acct_(hist, now, pc):
        return build(hist, now, pc["emails"], False, {})["providers"][0]["accounts"][0]
    W_ = {"wr": 900000, "wp": 604800}
    old_ = dict({"ts": 1000, "w": 0.9, "banked": 3, "bankedList": []}, **W_)
    none_ = {"ok": False, "note": "no usage cached yet"}
    def tick_(pc, hist, now, seat, email="new@x", new=(), load=None):
        with patch.dict(globals(), read_claude=lambda: {}, load_pcache=load or (lambda strict=False: json.loads(json.dumps(pc))), lift_awaits=lambda *a: None,
                        read_codex=lambda **k: ({"A": dict(seat)}, {"A": email} if email else {}), pcache_txn=lambda: __import__("contextlib").nullcontext(pc)):
            hist.append(newest_codex(sample(now, staged=([], {}, {}, {})), hist, new))
        return acct_(hist, now, pc)
    for start_ in ({"emails": {"codex": {"A": "old@x"}}}, {"codex_login": {"A": {"email": "Old@x"}}}):      # the first sample after an update has only the address shown so far
        pc_, hs_ = dict(json.loads(json.dumps(start_)), codex_fresh={"A": dict(old_, ts=1200, w=0.02)}), [{"t": 1000, "codex": {"A": old_}}]
        assert tick_(pc_, hs_, 1300, none_, None)["windows"]                                       # signed out for a moment: the login is still remembered
        ac_ = tick_(pc_, hs_, 2000, none_, new=[{"t": 1500, "codex": {"A": dict(old_, ts=1500)}}])
        assert ac_["email"] == "new@x" and not ac_["ok"] and not ac_["windows"] and "banked" not in ac_, ac_
        assert "w" not in carry_good(hs_, "codex")[-1]["codex"]["A"] and "@" not in json.dumps(hs_), hs_
        ev_ = rollout_records([(1900, "A", {"w": (0.95, 900000, 604800)}), (2500, "A", {"w": (0.1, 900000, 604800)})], set(), False, hs_)
        assert ev_[-1]["codex"]["A"]["w"] == 0.1 and ev_[-1]["codex"]["A"]["lg"] == 2000, ev_
        hs_ += ev_[-1:]
        for now_, new_ in ((2700, ev_[-1:]), (3000, ()), (3300, ())):                                # a reading only the logs have stays on show
            ac_ = tick_(pc_, hs_, now_, none_, new=new_)
            assert ac_["windows"][0]["used"] == 0.1 and "banked" not in ac_, (now_, ac_)
    pc_, hs_ = {"codex_login": {"A": {"email": "old@x"}}, "codex_fresh": {"A": dict(old_, ts=1200, w=0.02)}}, [{"t": 1000, "codex": {"A": old_}}]
    own_ = dict({"ts": 500, "w": 0.05}, **W_)                                                       # back to an account whose own cache is older than the other account's
    for now_ in (2000, 2300):
        ac_ = tick_(pc_, hs_, now_, own_)
        assert ac_["windows"][0]["used"] == 0.05 and ac_["readAt"] == 500 and "banked" not in ac_, (now_, ac_)
    ev_ = rollout_records([(1800, "A", {"w": (0.95, 900000, 604800)}), (2400, "Z", {"w": (0.5, 900000, 604800)})], set(), False, hs_)
    assert ev_[-1]["codex"]["A"]["w"] == 0.05, ev_                                                  # nor through a record another seat's event makes
    assert rollout_records([(2600, "Z", {"w": (0.5, 900000, 604800)})], set(), False, [{"t": 2000, "codex": {"A": dict(own_, lg=2000)}}, {"t": 2100, "codex": {"A": dict(own_, lg=2000)}}, {"t": 1990, "codex": {"A": dict(old_, ts=1900)}}])[-1]["codex"]["A"]["w"] == 0.05
    pc_, hs_ = {"codex_login": {"A": {"email": "new@x"}}}, [{"t": 1000, "codex": {"A": old_}}]
    assert tick_(pc_, hs_, 2000, none_)["windows"][0]["used"] == 0.9 and "lg" not in hs_[-1]["codex"]["A"]      # the same account: its last reading stays
    pc_, hs_ = {"codex_login": {"A": {"email": "old@x"}}}, [{"t": 1000, "codex": {"A": old_}}]
    tick_(pc_, hs_, 2000, none_)
    def bad_(strict=False):
        if strict:
            raise PcacheError("locked")
        return {}
    pc_["codex_fresh"] = {"A": dict(old_, ts=1200, w=0.02)}
    ac_ = tick_(pc_, hs_, 2100, none_, load=bad_)                                                    # the provider cache could not be read for a moment
    assert not ac_["windows"] and pc_["codex_login"]["A"] == {"email": "new@x", "since": 2000}, (ac_, pc_)
    pc_.clear()                                                                                      # the provider cache was deleted: the time of the change comes from the history
    for now_ in (2300, 2600):
        ac_ = tick_(pc_, hs_, now_, none_)
        assert not ac_["windows"] and "banked" not in ac_ and hs_[-1]["codex"]["A"]["lg"] == 2000, (now_, ac_)
    ac_ = tick_({}, hs_, 2900, old_, None)                                                           # and signed out as well, with the old account's cache still in the home
    assert not ac_["windows"] and "banked" not in ac_ and "w" not in hs_[-1]["codex"]["A"], (ac_, hs_[-1])
    assert not tick_({}, hs_, 3200, none_)["windows"]
    hx_ = hs_ + [{"t": 3300, "codex": {"A": {"ts": 3290, "w": 0.3, "wr": 900000, "wp": 604800, "lg": 2000}}}]
    assert tick_({}, hx_, 3500, old_, None)["windows"][0]["used"] == 0.3 and hx_[-1]["codex"]["A"] == dict(hx_[-2]["codex"]["A"]), hx_[-1]      # what this login has read since stays
    hs_.append({"t": 3300, "codex": {"A": dict(own_, lg=2000)}})                                     # the account's own older cache, once told apart, stays
    assert tick_({}, hs_, 3500, own_)["windows"][0]["used"] == 0.05 and hs_[-1]["codex"]["A"]["ts"] == 500, hs_[-1]
    assert _step({"A": {"w": 0.05, "wr": 900000}}, {"A": {"w": 0.8, "wr": 900000, "lg": 2000}}, "w", "codex") == 0, "a change of account is not use"
    assert abs(_step({"A": {"w": 0.05, "wr": 900000, "lg": 2000}}, {"A": {"w": 0.8, "wr": 900000, "lg": 2000}}, "w", "codex") - 0.75) < 1e-9

    with tempfile.TemporaryDirectory() as td, patch.dict(globals(), dashboard_settings=__import__("dashboard_settings")):
        for lab, mail in (("A", "new@x"), ("B", "old@x")):
            os.makedirs(os.path.join(td, "homes", lab))
            claim = __import__("base64").urlsafe_b64encode(json.dumps({"email": mail}).encode()).decode().rstrip("=")
            with open(os.path.join(td, "homes", lab, "auth.json"), "w", encoding="utf-8") as fh:
                json.dump({"tokens": {"id_token": "h.%s.s" % claim}}, fh)
        put(os.path.join(td, "homes", "A"), "rate-limits-1.json", cx(1_000_000, 90, "x", "old@x"))
        put(td, "rate-limits-a.json", cx(2_000_000, 80, "seat:A", "old@x"))
        assert read_codex(td)[0]["B"]["w"] == 0.8      # tagged with its old seat, but the account is in B now
        os.rename(os.path.join(td, "homes", "A", "auth.json"), os.path.join(td, "a.json"))      # A's login cannot be read for a moment: the last one seen still tells the accounts apart
        real_, pc_, hs_ = read_codex, {"codex_login": {"A": {"email": "new@x", "since": 1500}}}, []
        with patch.dict(globals(), read_claude=lambda: {}, load_pcache=lambda strict=False: json.loads(json.dumps(pc_)), lift_awaits=lambda *a: None,
                        read_codex=lambda **k: real_(td, **k), pcache_txn=lambda: __import__("contextlib").nullcontext(pc_)):
            sm_ = sample(2100, staged=([], {}, {}, {}))["codex"]
        assert "w" not in sm_["A"] and sm_["B"]["w"] == 0.8 and "A" not in pc_["emails"]["codex"], (sm_, pc_)
        put(td, "rate-limits-n.json", cx(1_900_000, 15, "x", "New@x"))
        seats, em = read_codex(td, None, pc_["codex_login"])
        assert seats["A"]["w"] == 0.15 and em == {"B": "old@x"}, (seats, em)                          # and its own usage still finds it
        os.remove(os.path.join(td, "cache-statusband-codex", "rate-limits-n.json"))
        os.rename(os.path.join(td, "a.json"), os.path.join(td, "homes", "A", "auth.json"))
        hm_ = os.path.join(td, "home")                                                                # with no folder given, the provider cache's logins are used (the log import, the weights)
        os.makedirs(os.path.join(hm_, ".codex", "homes", "A"))
        put(os.path.join(hm_, ".codex", "homes", "A"), "rate-limits-1.json", cx(1_000_000, 90, "seat:A", "old@x"))
        for kept_, want_ in (({"codex_login": {"A": {"email": "new@x"}}}, []), ({"emails": {"codex": {"A": "new@x"}}}, []), ({}, ["A"])):
            for by_ in (lambda sk: read_codex(None, sk), lambda sk: import_rollouts([], 3000, False), lambda sk: codex_measure(None, 3000)):
                sk_ = []
                with patch.dict(globals(), HOME=hm_, load_pcache=lambda strict=False: json.loads(json.dumps(kept_)), read_codex=lambda c=None, s=None, l=None: (real_(c, s, l), sk_.extend(s))[0]):
                    by_([])
                assert [x[0] for x in sk_] == want_, (kept_, sk_)
        put(td, "rate-limits-x.json", cx(3_000_000, 77, "x", "Old@x"))
        seats, em = read_codex(td)
        assert "w" not in seats["A"] and seats["B"]["w"] == 0.77, seats
        put(os.path.join(td, "homes", "A"), "rate-limits-survey.json", cx(1_500_000, 20, "seat:A", None))      # a survey saved before surveys named the address
        assert read_codex(td)[0]["A"]["w"] == 0.2
        for seen_, w_ in (({"email": "New@x"}, 0.2), ({"email": "New@x", "since": 1500}, 0.2), ({"email": "new@x", "since": 1600}, None), ({"email": "old@x"}, None)):      # it names nobody: its time decides
            sk_ = []
            assert read_codex(td, sk_, {"A": seen_})[0]["A"].get("w") == w_ and ("A" in [x[0] for x in sk_]) == bool(w_), (seen_, sk_)
        pc_, hs_ = {"codex_login": {"A": {"email": "old@x"}}}, [{"t": 1600, "codex": {"A": {"ts": 1500, "w": 0.2, "wr": 900000, "wp": 604800}}}]
        for now_ in (2100, 2400, 2700):      # the old account's survey stays in the home: never shown under the new address, nor after the provider cache is lost
            if now_ == 2700:
                pc_.clear()
            with patch.dict(globals(), read_claude=lambda: {}, load_pcache=lambda strict=False: json.loads(json.dumps(pc_)), lift_awaits=lambda *a: None,
                            read_codex=lambda **k: real_(td, **k), pcache_txn=lambda: __import__("contextlib").nullcontext(pc_)):
                hs_.append(newest_codex(sample(now_, staged=([], {}, {}, {})), hs_))
            ac_ = acct_(hs_, now_, pc_)
            assert ac_["email"] == "new@x" and not ac_["windows"] and hs_[-1]["codex"]["A"]["lg"] == 2100, (now_, ac_, hs_[-1])
        with patch.dict(globals(), dashboard_settings=object()):      # an older dashboard_settings.py: no addresses, but still readings
            seats, em = read_codex(td)
            assert em == {} and seats["A"]["w"] == 0.77, (seats, em)

    # xAI: the address is the login file's own. read_live: a read that establishes none drops the previous one
    with tempfile.TemporaryDirectory() as td, patch.dict(globals(), HOME=td, http_json=lambda req, timeout=10: (401, None)):
        os.makedirs(os.path.join(td, ".grok"))
        with open(os.path.join(td, ".grok", "auth.json"), "w", encoding="utf-8") as fh:
            json.dump({"https://auth.example": {"key": "k", "email": "grok@example.com"}}, fh)
        cache_ = {}
        read_live("grok", "grok", fetch_grok, 300, 1000, True, cache_)
        assert cache_["emails"] == {"grok": {"grok": "grok@example.com"}} and "grok@" not in json.dumps(cache_["grok"]["seat"]), cache_
        os.remove(os.path.join(td, ".grok", "auth.json"))
        read_live("grok", "grok", fetch_grok, 300, 2000, True, cache_)
        assert cache_["emails"] == {"grok": {}}, cache_

    # An unknown address clears the display but does not break the comparison with the last known login.
    for mail_, expected_ in (("b@x.example", 3000), ("A@x.example", None)):
        cache_, seats_ = {}, []
        for now_, address_ in ((1000, "a@x.example"), (2000, None), (3000, mail_)):
            seats_.append(read_live("grok", "grok", lambda n: ({"ts": n}, address_), 300, now_, True, cache_))
            if not address_:
                assert not cache_["emails"]["grok"]
        assert seats_[-1].get("lg") == expected_ and "@" not in json.dumps(seats_), seats_

    # A failed read under a new login, then an exception: only an unchanged login can reuse the good reading.
    for pid_, live_ in (("grok", _live_grok), ("muse", _live_muse), ("kimi", _live_kimi)):
        for mail_, expected_ in (("b@x.example", 2000), ("a@x.example", None)):
            cache_, rows_ = {}, [{"t": t} for t in (1000, 2000, 3000)]
            def fetch_(now):
                if now == 3000:
                    raise RuntimeError()
                return ({"ts": now, "w": 0.5}, "a@x.example") if now == 1000 else ({"ok": False}, mail_)
            with patch.dict(globals(), {"fetch_" + pid_: fetch_}, kimi_login_stamp=lambda: None, applog=lambda msg: None):
                for row_ in rows_:
                    live_(row_, cache_, row_["t"], True)
            assert rows_[-1][pid_][pid_].get("lg") == expected_, (pid_, rows_)
            assert ("w" in latest_of(rows_, pid_)[pid_][pid_]) == (expected_ is None), (pid_, rows_)

    # Claude emails: email.txt wins (trimmed), the backfill map fills in only when the file is missing or empty
    with tempfile.TemporaryDirectory() as td:
        for lab, txt in (("A", " new-a@x.org " + os.linesep), ("B", "  " + os.linesep), ("C", None), ("D", "d@x.org")):
            os.makedirs(os.path.join(td, lab))
            open(os.path.join(td, lab, "token.txt"), "w").write("SECRET")
            if txt is not None:
                open(os.path.join(td, lab, "email.txt"), "w", encoding="utf-8", newline="").write(txt)
        assert seat_emails(td, {"A": "old-a@x.org", "B": "b@x.org", "C": "c@x.org"}) == {"A": "new-a@x.org", "B": "b@x.org", "C": "c@x.org", "D": "d@x.org"}
        assert seat_emails(os.path.join(td, "nope"), {"A": "a"}) == {"A": "a"}

    # grok and cursor responses
    g = parse_grok({"config": {"currentPeriod": {"type": "X", "start": "2026-11-09T22:57:09.651+00:00", "end": "2026-11-16T22:57:09.651+00:00"}, "creditUsagePercent": 22.0}})
    assert g["w"] == 0.22 and g["wp"] == WEEK and g["wr"] - 1_700_000_000 > 0, g
    assert parse_grok({"error": 1}) is None and parse_grok(None) is None
    assert "cursor" not in PROVIDERS and not any(n in globals() for n in ("fetch_cursor", "parse_cursor"))     # A: Cursor is gone
    # Muse Code: unknown fields stay unknown, a failed read is a note, never a zero
    muse_loader_selftest()
    muse_selftest()
    ms = muse_seat({"ok": True, "tier": "Power Usage", "five_hour_used_percent": 12.0, "five_hour_resets_at": "11 PM", "weekly_used_percent": None, "weekly_resets_at": None, "parse_notes": ["Weekly usage % not found in text."]}, 50)
    assert ms["s"] == 0.12 and "w" not in ms and ms["ts"] == 50 and ms["plan"] == "Power Usage" and "5-hour resets 11 PM" in ms["note"], ms
    assert muse_seat({"ok": False, "error": "`muse` was not found on PATH."}, 1) == {"ok": False, "note": "`muse` was not found on PATH."}
    assert muse_seat({"ok": True, "parse_notes": ["x"]}, 1)["ok"] is False and muse_seat(None, 1)["ok"] is False
    assert "Muse usage not recognised: x | Please log in" == muse_seat({"ok": True, "parse_notes": ["x"], "raw": "\n  Please log in  \nmore"}, 1)["note"] and muse_seat({"ok": True, "raw": "y" * 500}, 1)["note"].endswith("| " + "y" * 120)     # the CLI's first line, trimmed, rides along in the note
    en_ = muse_seat({"ok": True, "raw": "Muse Code usage for elie@example.com\nnothing"}, 1)["note"]
    assert "<email>" in en_ and "@example.com" not in en_, en_      # the account address never rides along in a note
    rn_ = muse_seat({"ok": True, "five_hour_used_percent": 10.0, "weekly_resets_at": "in 2d 3h"}, 1)
    assert "in 2d" not in rn_.get("note", "") and "w" not in rn_, rn_      # an "in ..." reset is never put in the note (relative text goes stale), with or without a *_resets_in_s
    assert "resets" not in muse_seat({"ok": True, "five_hour_used_percent": 10.0, "weekly_resets_at": "In 2 days (Monday)"}, 1).get("note", "")      # any "in ..." reset, whatever its shape (no seconds given), stays out of the note
    assert muse_seat({"ok": True, "five_hour_used_percent": 10.0, "tier": "Pro (elie@example.com)"}, 1)["plan"] == "Pro (<email>)"      # an address in the tier text is redacted
    assert "in 3h" not in muse_seat({"ok": True, "five_hour_used_percent": 10.0, "five_hour_resets_at": "in 3h (about)"}, 1).get("note", "")      # an "in ..." reset is never in the note, even when its window has a value
    assert "@example.com" not in muse_seat({"ok": True, "five_hour_used_percent": 10.0, "weekly_resets_at": "Monday (billing: elie@example.com)"}, 1)["note"]      # reset text is redacted too
    assert "@example.com" not in muse_seat({"ok": False, "error": "login as elie@example.com"}, 1)["note"]      # and the script's error
    assert "Weekly resets Monday" in muse_seat({"ok": True, "five_hour_used_percent": 10.0, "weekly_resets_at": "Monday"}, 1)["note"]      # an absolute one stays
    assert fetch_muse.__doc__ and (shutil.which("muse") or fetch_muse(1) == (None, None))      # no muse CLI: no seat is recorded, so the provider has no account
    globals()["fetch_muse"] = lambda now_: (None, None)      # the rest of the self-test must never run the real CLI (a live account query)
    assert muse_seat({"ok": True, "five_hour_used_percent": 40.0, "five_hour_resets_in_s": 2760, "weekly_used_percent": 250.0}, 1000)["sr"] == 3760 and "w" not in muse_seat({"ok": True, "five_hour_used_percent": 1.0, "weekly_used_percent": 250.0}, 1)
    assert all("resets" not in muse_seat({"ok": True, "five_hour_used_percent": 10.0, "weekly_resets_at": t_}, 1).get("note", "") for t_ in ("2d 3h", "after 46m", "within 2h", " 1.5 hours", "In 2 days", "11:40 PM (in 46m)", "Mon 2 PM (in 3d 4h)", "3:00 PM tomorrow", "2d3h", "4h12m", "1h46m", "(in3h)", "an hour from now", "a day", "Monday (an hour)", "a few minutes", "less than a minute", "soon", "now", "a couple of minutes", "shortly", "next week", "end of the week", "two hours")) and all(t_ in muse_seat({"ok": True, "five_hour_used_percent": 10.0, "weekly_resets_at": t_}, 1)["note"] for t_ in ("Monday 2 PM", "3 Dec", "2 May", "Dec 3", "11:00 PM", "2026-12-10 14:00", "Nov 24 at 2:00 PM", "1st Dec", "2 Sept", "Mon, Dec 8 9:00 AM PST")), "reset text with anything relative in it stays out of the note; an absolute one stays"
    nr = muse_seat({"ok": True, "five_hour_used_percent": 40.0, "five_hour_resets_at": "in 46m", "five_hour_resets_in_s": 2760, "weekly_used_percent": 20.0, "weekly_resets_at": "Monday"}, 1000)
    assert nr["sr"] == 3760 and nr["note"] == "Weekly resets Monday", nr      # a relative reset is the reset time, not stale "in 46m" text in the note
    ma_, mb_ = {"muse": {"ts": 1000, "w": 0.6}}, {"muse": {"ts": 1300, "w": 0.6, "wr": 1300 + 82800}}
    assert _step(ma_, mb_, "w", "muse") == 0 and _step(ma_, ma_, "w", "muse") == 0, "a reset missing on the earlier Muse read is not a window reset"
    assert _step({"muse": {"ts": 1000, "w": 0.6, "wr": 500000}}, {"muse": {"ts": 4599, "w": 0.6, "wr": 500000 + 3603}}, "w", "muse") == 0, "Muse reset text is hour-rounded: a reset just over an hour later is not a reset"
    assert _step({"x": {"ts": 1000, "w": 0.6, "wr": 500000}}, {"x": {"ts": 4599, "w": 0.1, "wr": 500000 + 3603}}, "w", "claude") == 0.1, "any other provider: a reset over an hour later still counts"
    assert _step({"muse": {"ts": 1000, "w": 0.6, "wr": 2000}}, {"muse": {"ts": 1300, "w": 0.1, "wr": 2000 + 604800}}, "w", "muse") == 0.1, "both readings carry a reset and it moved: a real reset still counts"
    assert _step({"muse": {"ts": 1000, "w": 0.9}}, {"muse": {"ts": 1300, "w": 0.05, "wr": 1300 + 604000}}, "w", "muse") == 0.05, "no earlier reset, use fell to under half: a reset"
    assert _step({"muse": {"ts": 1000, "w": 0.5}}, {"muse": {"ts": 1300, "w": 0.4999, "wr": 9999}}, "w", "muse") == 0, "no earlier reset and only a small dip in use: not a reset"
    mb = build([{"t": 1000, "muse": {"muse": muse_seat({"ok": True, "five_hour_used_percent": 25.0, "weekly_used_percent": 50.0}, 1000)}}], 1100)["providers"][0]
    assert mb["id"] == "muse" and mb["name"] == "Muse (Meta)" and [x["label"] for x in mb["limits"]] == ["5-hour", "Weekly"], mb
    assert all(x.get("noProj") for x in mb["limits"]), "a Muse limit whose reset is unknown is not projected (no made-up Empty time)"
    assert "sr" not in muse_seat({"ok": True, "five_hour_used_percent": 12.0, "five_hour_resets_in_s": 183600}, 1000) and muse_seat({"ok": True, "weekly_used_percent": 12.0, "weekly_resets_in_s": 183600}, 1000)["wr"] == 184600, "a 5-hour reset days away belongs to another window: unknown"
    assert muse_seat({"ok": True, "weekly_used_percent": 1.0, "tier": "Pro · renews in 3 days"}, 1)["plan"] == "Pro", "a relative renewal in the plan text would go stale in the kept plan note"
    mi_ = build([{"t": 1000, "muse": {"muse": muse_seat({"ok": True, "allowance_reason": "server_sent_no_usage"}, 1000)}}], 1100)["providers"][0]
    assert [(x["label"], x.get("idle")) for x in mi_["limits"]] == [("5-hour", True)] and tpl_idle().count("—") == 2, "an idle Muse shows its 5-hour card as an em dash, never 0%"
    idle_ = muse_seat({"ok": True, "allowance_reason": "server_sent_no_usage"}, 1300)
    real_ = {"ts": 1000, "s": 0.5, "sr": 1000 + 3600, "w": 0.79, "wr": 1000 + 5 * DAY}
    def mp_(recs, now):
        return build([{"t": t, "muse": {"muse": s}} for t, s in recs], now)["providers"][0]
    mc_ = mp_([(1000, real_), (1300, idle_)], 1400)      # idle after a real read: weekly, its history, the counts and the plan note all stay; only the 5-hour card is "—"
    assert [(x["id"], bool(x.get("idle"))) for x in mc_["limits"]] == [("s", True), ("w", False)] and round(mc_["limits"][1]["now"]) == 21 and mc_["limits"][1]["hist"], mc_["limits"]
    assert (mc_["total"], mc_["loaded"], mc_["signed"]) == (1, 1, 1), mc_
    md_ = mp_([(1000, real_), (1300, idle_), (1600, {"ok": False, "note": "timed out"})], 1700)      # a real failure after idle is not "idle": no idle card, weekly kept, the failure is the note
    assert [x["id"] for x in md_["limits"]] == ["w"] and "timed out" in md_["accounts"][0]["note"].lower(), md_["limits"]
    me_ = mp_([(1300, idle_)], 1400)      # idle with no earlier read: the idle card, and a loaded account
    assert [(x["id"], bool(x.get("idle"))) for x in me_["limits"]] == [("s", True)] and (me_["total"], me_["loaded"], me_["signed"]) == (1, 1, 1), me_
    mf_ = mp_([(1000, dict(real_, wr=1500)), (1300, idle_)], 2000)      # weekly reset passed while idle: 100% left again, not the old 79% used
    assert next(x for x in mf_["limits"] if x["id"] == "w")["now"] == 100.0, mf_["limits"]
    mg_ = mp_([(1000, real_), (1000 + 7200, idle_), (1000 + 50000, idle_)], 51100)      # a long gap (closed laptop) and a long idle chain: weekly still carried from the last real read
    assert [x["id"] for x in mg_["limits"]] == ["s", "w"] and round(mg_["limits"][1]["now"]) == 21, mg_["limits"]
    mj_ = mp_([(1000, real_), (1000 + 3 * DAY, muse_seat({"ok": True, "allowance_reason": "server_sent_no_usage"}, 1000 + 3 * DAY)), (1000 + 3 * DAY + 300, muse_seat({"ok": True, "allowance_reason": "server_sent_no_usage"}, 1000 + 3 * DAY + 300))], 1000 + 3 * DAY + 400)      # a multi-day gap, each idle read stamped at its own time: weekly still carried (a re-added time cap would hide it)
    assert [x["id"] for x in mj_["limits"]] == ["s", "w"] and round(mj_["limits"][1]["now"]) == 21, mj_["limits"]
    mk_ = mp_([(1000, real_), (1000 + 7200, muse_seat({"ok": True, "allowance_reason": "server_sent_no_usage"}, 1000 + 7200)), (1000 + 7500, {"ok": False, "note": "timed out"})], 1000 + 7600)      # real read, idle 2 h later, then a failure: counts stay 1/1/1 and weekly is shown, the failure is the note
    assert (mk_["total"], mk_["loaded"], mk_["signed"]) == (1, 1, 1) and [x["id"] for x in mk_["limits"]] == ["w"] and round(mk_["limits"][0]["now"]) == 21 and "timed out" in mk_["accounts"][0]["note"].lower(), mk_
    mh_ = mp_([(1000, real_), (1100, {"ok": False, "note": sorted(SIGNED_OUT_NOTES)[0]}), (1300, idle_)], 1400)      # signed out between the real read and the idle one: nothing carried
    assert [x["id"] for x in mh_["limits"]] == ["s"], mh_["limits"]
    lc_, lh_ = {}, []                                    # another Muse account, with no signed-out read in between: nothing of the account before it, on an idle read or a failed one
    failed_ = {"ok": False, "note": "timed out"}
    for now_, seat_, mail_, want_ in ((1000, real_, "old@x", ["s", "w"]), (1300, idle_, "Old@x", ["s", "w"]), (1600, idle_, "new@x", ["s"]), (1900, failed_, "new@x", []),
                                      (2200, dict(real_, ts=2200), "new@x", ["s", "w"]), (2500, idle_, "new@x", ["s", "w"]), (2800, failed_, "old@x", [])):
        lh_.append({"t": now_, "muse": {"muse": read_live("muse", "muse", lambda n: (dict(seat_, ts=now_) if seat_.get("ts") else dict(seat_), mail_), 300, now_, True, lc_)}})
        got_ = mp_([(h["t"], h["muse"]["muse"]) for h in lh_], now_ + 50)
        assert [x["id"] for x in got_["limits"]] == want_ and lc_["muse"].get("lg") == (2800 if now_ == 2800 else 1600 if now_ >= 1600 else None), (now_, got_["limits"], lc_)
    cache_ = {"pnote": {"muse": "Plan: Pro"}}
    from unittest.mock import patch
    with patch.dict(globals(), fetch_muse=lambda n_: (muse_seat({"ok": True, "allowance_reason": "server_sent_no_usage"}, n_), None)):
        _live_muse({}, cache_, 5000, True)
    assert cache_["pnote"]["muse"] == "Plan: Pro", "an idle read keeps the cached plan note"
    mr_ = build([{"t": 1000, "muse": {"muse": muse_seat({"ok": True, "five_hour_used_percent": 25.0, "five_hour_resets_in_s": 7200, "weekly_used_percent": 50.0}, 1000)}}], 1100)["providers"][0]
    assert [bool(x.get("noProj")) for x in mr_["limits"]] == [False, True], "a known reset is projected; only the unknown one is not"
    tpl_ = open(os.path.join(HERE, "usage-dashboard.template.html"), encoding="utf-8").read()
    assert tpl_.count("quotaProject(") == 1 and re.search(r"if \(!drain && [^|\n]*lim\.seats\.length && !lim\.noProj\) \{[^\n]*\n\s*pr = quotaProject\(", tpl_), "the page must act on noProj: no quotaProject for a limit with an unknown reset"
    assert not any(p["id"] == "muse" for p in build([{"t": 1000, "muse": {"muse": muse_seat({"ok": True, "five_hour_used_percent": 25.0, "weekly_used_percent": 50.0}, 1000)}}, {"t": 1100, "muse": {}}], 1200)["providers"]), "muse gone: its newest empty snapshot retires the account"
    # Gemini through Google's Cloud Code quota API (the response shape of retrieveUserQuotaSummary, as observed 2026-11-22)
    GQ_ = {"groups": [
        {"displayName": "Gemini Models", "description": "d", "buckets": [
            {"bucketId": "a", "displayName": "Weekly", "window": "weekly", "resetTime": "2026-11-29T10:00:00Z", "remainingFraction": 0.41},
            {"bucketId": "b", "displayName": "5 hour", "window": "5h", "resetTime": "2026-11-22T15:00:00Z"}]},                    # no remainingFraction: 0 left
        {"displayName": "Claude and GPT models", "buckets": [
            {"window": "weekly", "resetTime": "2026-11-29T10:00:00Z", "remainingFraction": 1}, {"window": "5h", "resetTime": "2026-11-22T15:00:00Z", "remainingFraction": 1}]},
        {"displayName": "Gemini 4 Argon", "buckets": [{"window": "weekly", "resetTime": "2026-11-29T10:00:00.1234567Z", "remainingFraction": 1}, {"window": "monthly", "remainingFraction": 0.5}]}]}
    gq = parse_gemini_quota(GQ_, 1000)
    gw = lambda g, w: gemini_pool_id([g, w])
    assert [gq["n"][k] for k in gq["n"]] == ["Gemini Models · Weekly", "Gemini Models · 5-hour", "Claude and GPT models · Weekly", "Claude and GPT models · 5-hour", "Gemini 4 Argon · Weekly"], gq["n"]
    assert gq[gw("Gemini Models", "weekly")] == 0.59 and gq[gw("Gemini Models", "weekly") + "p"] == WEEK and gq[gw("Gemini Models", "5h")] == 1.0 and gq[gw("Gemini Models", "5h") + "p"] == 18000
    assert gq[gw("Gemini 4 Argon", "weekly")] == 0.0 and gq[gw("Gemini Models", "weekly") + "r"] > 1_700_000_000 and gq["ts"] == 1000       # the unknown "monthly" bucket is skipped
    assert parse_gemini_quota({"groups": []}, 1) is None and parse_gemini_quota({}, 1) is None and parse_gemini_quota(None, 1) is None and parse_gemini_quota({"groups": [{"buckets": []}]}, 1) is None
    gqb = build([{"t": 1000, "gemini": {"antigravity": gq}}], 1100, {}, False, {})["providers"][0]
    assert gqb["id"] == "gemini" and len(gqb["accounts"][0]["windows"]) == 5 and gqb["accounts"][0]["windows"][0]["label"] == "Gemini Models · Weekly", gqb["accounts"][0]["windows"][0]
    assert gqb["accounts"][0]["windows"][4]["used"] == 0.0 and gqb["accounts"][0]["windows"][0]["used"] == 0.59
    cred_ = lambda exp, rt="R1": json.dumps({"token": {"access_token": "A1", "refresh_token": rt, "expiry": exp}, "id_token_email": "me@x.example"}).encode()
    gl = gemini_login(cred_("2026-11-22T07:53:34.3845412-05:00"))
    assert gl["access"] == "A1" and gl["refresh"] == "R1" and gl["email"] == "me@x.example" and gl["exp"] == 1_795_352_014, gl
    assert gemini_login(b"nope") is None and gemini_login(b"{}") is None and gemini_login(b'{"token":{"access_token":""}}') is None and gemini_login(b'{"token":{"access_token":"a","expiry":"x"}}') is None
    calls_ = []

    def fake_post(req, timeout=10):
        calls_.append((req.full_url.split(":")[-1], req.get_header("Authorization"), req.get_header("User-agent")))
        u = req.full_url
        if u.endswith("loadCodeAssist"):
            return 200, {"cloudaicompanionProject": "proj-1"}
        if u.endswith("retrieveUserQuotaSummary"):
            assert json.loads(req.data) == {"project": "proj-1"}
            return (401, {}) if req.get_header("Authorization") == "Bearer BAD" else (200, GQ_)
        return 200, {"access_token": "A2", "expires_in": 3599}
    GEMINI_TOKEN.clear(), GEMINI_PROJECT.clear()
    far_ = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3000))
    seat_, why_ = read_gemini_api(time.time(), lambda t: cred_(far_), fake_post, "9.9.9")
    assert why_ == "" and seat_["email"] == "me@x.example" and len(seat_["n"]) == 5 and [c[0] for c in calls_] == ["loadCodeAssist", "retrieveUserQuotaSummary"], calls_
    assert calls_[0][1] == "Bearer A1" and calls_[0][2] == "antigravity/hub/9.9.9 windows/amd64"        # the saved token while it lasts, the user agent that returns every group
    calls_.clear()
    seat_, why_ = read_gemini_api(time.time(), lambda t: cred_("2020-01-01T00:00:00Z"), fake_post, "9.9.9", refresh=lambda rt, post: ("A2", int(time.time()) + 3000))
    assert why_ == "" and calls_[-1][1] == "Bearer A2" and [c[0] for c in calls_] == ["retrieveUserQuotaSummary"] and GEMINI_TOKEN["access"] == "A2"      # expired: refreshed, project remembered
    calls_.clear()
    read_gemini_api(time.time(), lambda t: cred_("2020-01-01T00:00:00Z"), fake_post, "9.9.9", refresh=lambda rt, post: 1 / 0)
    assert calls_[-1][1] == "Bearer A2"                                                                  # the refreshed token is reused from memory, no second refresh
    assert read_gemini_api(5, lambda t: None, fake_post) == (None, None) and read_gemini_api(5, lambda t: b"junk", fake_post) == (None, None)       # no credential
    assert read_gemini_api(time.time(), lambda t: cred_("2020-01-01T00:00:00Z", None), fake_post)[1] == GEMINI_EXPIRED            # expired and no refresh token
    GEMINI_TOKEN.clear()
    assert read_gemini_api(time.time(), lambda t: cred_("2020-01-01T00:00:00Z"), fake_post, refresh=lambda rt, post: ("expired", 0)) == (None, GEMINI_EXPIRED)
    assert "could not refresh" in read_gemini_api(time.time(), lambda t: cred_("2020-01-01T00:00:00Z"), fake_post, refresh=lambda rt, post: (None, 0))[1]
    GEMINI_TOKEN.clear()
    far_ = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3000))
    calls_.clear()
    stale_ = lambda t: json.dumps({"token": {"access_token": "BAD", "refresh_token": "R1", "expiry": far_}}).encode()
    seat_, why_ = read_gemini_api(time.time(), stale_, fake_post, "9.9.9", refresh=lambda rt, post: ("A2", int(time.time()) + 3000))
    assert why_ == "" and [c[1] for c in calls_ if c[0] == "retrieveUserQuotaSummary"] == ["Bearer BAD", "Bearer A2"]       # the API refuses a token that looked valid: one refresh, one retry
    assert [c[0] for c in calls_] == ["loadCodeAssist", "retrieveUserQuotaSummary", "loadCodeAssist", "retrieveUserQuotaSummary"], calls_      # and the project cached by the first call is looked up again for the retry
    scans_ = []                                                                                          # the installed app is scanned one thread at a time, and again only when language_server.exe changed (whatever the last scan found)
    sig_ = [("m1", 10)]
    gp_ = [threading.Thread(target=gemini_pairs, args=(lambda: (scans_.append(1), time.sleep(0.05), [])[2], lambda: sig_[0])) for _ in range(4)]
    keep_gs_, keep_gp_ = dict(GEMINI_SCAN), list(GEMINI_PAIRS)
    GEMINI_SCAN.update(scanned=False, sig=None)
    try:
        [t_.start() for t_ in gp_]
        [t_.join() for t_ in gp_]
        assert scans_ == [1] and gemini_pairs(lambda: scans_.append(2) or [], lambda: sig_[0]) == GEMINI_PAIRS and scans_ == [1]       # four threads, one scan; the file is unchanged: no rescan
        assert gemini_pairs(lambda: scans_.append(3) or [], lambda: sig_[0]) == [] and scans_ == [1]
        sig_[0] = ("m2", 10)                                                                                 # an app update changed the file: scanned again, and it finds them
        assert gemini_pairs(lambda: scans_.append(4) or [("i", "s")], lambda: sig_[0]) == [("i", "s")] and scans_ == [1, 4]
        assert gemini_pairs(lambda: scans_.append(5) or [("x", "y")], lambda: sig_[0]) == [("i", "s")] and scans_ == [1, 4]            # found, and the file is unchanged: not scanned again
        sig_[0] = ("m3", 11)                                                                                 # another app update: scanned again even though pairs are known
        assert gemini_pairs(lambda: scans_.append(6) or [("j", "t")], lambda: sig_[0]) == [("j", "t")] and scans_ == [1, 4, 6]        # and what it finds replaces them
        sig_[0] = ("m4", 12)
        assert gemini_pairs(lambda: scans_.append(7) or [], lambda: sig_[0]) == [("j", "t")] and scans_ == [1, 4, 6, 7]                # a scan that finds none (a busy file) keeps the known pairs ...
        assert gemini_pairs(lambda: scans_.append(8) or [("k", "u")], lambda: sig_[0]) == [("j", "t")] and scans_ == [1, 4, 6, 7]       # ... and is not repeated while the file is unchanged
        GEMINI_PAIRS[:] = []
        GEMINI_SCAN.update(scanned=False, sig=None)
        assert gemini_pairs(lambda: scans_.append(9) or [], lambda: None) == [] and GEMINI_SCAN["sig"] is None and GEMINI_SCAN["scanned"]      # no file at all
        assert gemini_pairs(lambda: scans_.append(10) or [], lambda: None) == [] and scans_ == [1, 4, 6, 7, 9]       # still none: not rescanned
        assert gemini_pairs(lambda: scans_.append(11) or [], lambda: ("m5", 1)) == [] and scans_ == [1, 4, 6, 7, 9, 11]    # it appeared: scanned
    finally:
        GEMINI_SCAN.update(keep_gs_)
        GEMINI_PAIRS[:] = keep_gp_
    assert read_gemini_api(5, lambda t: cred_(far_), lambda req, timeout=10: (500, {}))[1] == "Antigravity usage unavailable (HTTP 500)"
    assert read_gemini_api(5, lambda t: cred_(far_), lambda req, timeout=10: (0, "URLError"))[1] == "Antigravity usage unavailable (network error (URLError))"
    GEMINI_PROJECT.clear()
    assert "unexpected response" in read_gemini_api(5, lambda t: cred_(far_), lambda req, timeout=10: (200, {"cloudaicompanionProject": "p"}))[1]
    GEMINI_PROJECT.clear()
    assert "no Cloud Code project" in read_gemini_api(5, lambda t: cred_(far_), lambda req, timeout=10: (200, {}))[1]
    GEMINI_PROJECT.clear()
    # the OAuth refresh: client pairs are read from the installed app at run time; the first pair Google accepts is remembered
    with tempfile.TemporaryDirectory() as ld_:
        fakeexe_ = os.path.join(ld_, "language_server.exe")
        cid_ = lambda n: ("123456789012-" + "abcdefghijklmnopqrstuvwxyz012345"[:30 + n % 2] + ".apps.googleusercontent.com").encode()
        open(fakeexe_, "wb").write(b"\0" * (9 << 20) + b"junk" + cid_(0) + b"\0" + b"GOCSPX-" + b"s" * 28 + b"\0xx" + cid_(1) + b"GOCSPX-" + b"t" * 28 + b"\0")      # past one 8 MB read
        prs_ = gemini_oauth_pairs(fakeexe_)
        assert len(prs_) == 4 and prs_[0][1] == "GOCSPX-" + "s" * 28 and gemini_oauth_pairs(os.path.join(ld_, "missing.exe")) == []
    tried_ = []

    def tok_post(req, timeout=10):
        body = urllib.parse.parse_qs(req.data.decode())
        tried_.append((body["client_id"][0][-8:], body["client_secret"][0][7:9]))
        return (200, {"access_token": "N1", "expires_in": 100}) if body["client_secret"][0][7] == "t" else (400, {"error": "invalid_client"})
    pl2_ = list(prs_)
    got_ = gemini_refresh("R1", tok_post, pl2_)
    assert got_[0] == "N1" and len(tried_) == 2 and got_[1] > time.time() and pl2_[0][1][7] == "t"           # one pair refused, the second accepted, and tried first next time
    pl_ = list(prs_)
    assert gemini_refresh("R1", lambda r, t=10: (400, {"error": "invalid_grant"}), pl_) == ("expired", 0) and gemini_refresh("R1", lambda r, t=10: (0, "x"), pl_) == (None, 0)
    assert gemini_refresh("R1", lambda r, t=10: (500, None), pl_) == (None, 0) and gemini_refresh("R1", tok_post, []) == (None, 0)
    # the fallback: no credential asks the running language server (the older IDE); neither -> sign in once
    assert read_gemini_any(1, lambda n: (None, None), lambda n: ({"ts": 1}, "")) == ({"ts": 1}, "")
    assert read_gemini_any(1, lambda n: (None, None), lambda n: (None, LS_OFF)) == (None, GEMINI_NO_LOGIN)
    assert read_gemini_any(1, lambda n: (None, GEMINI_EXPIRED), lambda n: ({"ts": 1}, "")) == (None, GEMINI_EXPIRED)      # a credential that does not work is not hidden by the fallback
    assert read_gemini_any(1, lambda n: ({"ts": 2}, ""), lambda n: 1 / 0) == ({"ts": 2}, "")
    assert gemini_version(os.path.join(tempfile.gettempdir(), "no-such-antigravity.exe")) == GEMINI_VER and re.fullmatch(r"\d+\.\d+\.\d+", gemini_version())
    # Kimi Code: fixture-tested only (no account to read a real answer from)
    KJ_ = {"usages": {"limit_5h": {"used_ratio": 0.25, "reset_time": "2026-11-22T15:00:00Z"}, "limit_7d": {"used_ratio": "0.5", "reset_time": "2026-11-29T10:00:00.5Z"},
                      "limit_month_total": {"used_ratio": 1.7, "reset_time": "soon"}, "limit_month_code": {"reset_time": "2026-12-01T00:00:00Z"}}, "boosterWallet": {"balance": {"type": "BOOSTER"}}}
    ks = kimi_seat(KJ_, 1000)
    assert ks["s"] == 0.25 and ks["sp"] == 18000 and ks["w"] == 0.5 and ks["wp"] == WEEK and ks["m"] == 1.0 and "mr" not in ks and "c" not in ks and ks["sr"] > 1_700_000_000 and ks["ts"] == 1000, ks
    assert kimi_seat({"usages": {}}, 1) is None and kimi_seat({}, 1) is None and kimi_seat(None, 1) is None and kimi_seat({"usages": {"limit_5h": {"used_ratio": "x"}}}, 1) is None
    kb_ = build([{"t": 1000, "kimi": {"kimi": ks}}], 1100, {}, False, {})["providers"][0]
    assert kb_["id"] == "kimi" and kb_["name"] == "Kimi" and [x["label"] for x in kb_["limits"]] == ["5-hour", "Weekly", "Monthly"] and len(kb_["accounts"][0]["windows"]) == 3, kb_["limits"]
    with tempfile.TemporaryDirectory() as kh_:
        cd_ = os.path.join(kh_, "credentials")
        os.makedirs(cd_)
        wk_ = lambda name, tok, exp, age=0: (open(os.path.join(cd_, name), "w").write(json.dumps({"access_token": tok, "refresh_token": "r", "expires_at": exp})), os.utime(os.path.join(cd_, name), (time.time() - age,) * 2))
        assert kimi_token(100, kh_) == ("none", None) and not kimi_installed(kh_, lambda n: None)
        wk_("kimi-code.json", "", 0)                                                                    # a revoked login (empty access token)
        assert kimi_token(100, kh_) == ("none", None)
        wk_("kimi-code.json", "T1", 50, age=10)
        assert kimi_token(100, kh_) == ("expired", None) and kimi_token(10, kh_) == ("ok", "T1")        # 30 s of margin
        wk_("other.json", "T2", 5000)                                                                    # ANOTHER file, newer and with a good token: only kimi-code.json is Kimi's login, never this one
        assert kimi_token(100, kh_) == ("expired", None) and kimi_token(10, kh_) == ("ok", "T1")
        open(os.path.join(cd_, "kimi-code.json"), "w").write("not json")                                 # Kimi's own file is unreadable: none, not another file's token
        assert kimi_token(100, kh_) == ("none", None) and kimi_token(10, kh_) == ("none", None)
        os.remove(os.path.join(cd_, "kimi-code.json"))                                                  # absent: signed out, although other.json holds a good token
        assert kimi_token(100, kh_) == ("none", None) and kimi_token(10, kh_) == ("none", None)
        wk_("kimi-code.json", "", 5000, age=1)                                                          # a revoked login (empty access token)
        assert kimi_token(100, kh_) == ("none", None)
        wk_("kimi-code.json", "T3", 5000, age=500)                                                      # older than other.json, and still the one that is used
        assert kimi_token(100, kh_) == ("ok", "T3")
        assert kimi_installed(kh_, lambda n: "x") and kimi_base(kh_) == KIMI_BASES["mainland-cn"]
        os.makedirs(os.path.join(kh_, "bin"))                                                           # installed in its own bin folder, so fetch_kimi below does not depend on a real `kimi` on this machine's PATH
        open(os.path.join(kh_, "bin", "kimi.exe" if os.name == "nt" else "kimi"), "w").close()
        open(os.path.join(kh_, "region"), "w").write("global\n")
        assert kimi_base(kh_) == KIMI_BASES["global"]
        os.environ["KIMI_CODE_BASE_URL"] = "https://k.example/coding/v1/"
        try:
            assert kimi_base(kh_) == "https://k.example/coding/v1"
            os.environ["KIMI_CODE_BASE_URL"] = "http://k.example/coding/v1"                               # plain http: the token goes nowhere, not in clear and not to the official host
            assert kimi_base(kh_) is None
            nreq_ = []
            assert fetch_kimi(1000, kh_, lambda r, t=10: (nreq_.append(r), (200, KJ_))[1])[0]["note"].startswith("Kimi usage not read") and nreq_ == []
            os.environ["KIMI_CODE_BASE_URL"] = "HTTPS://K.example/v1"
            assert kimi_base(kh_) == "HTTPS://K.example/v1"
        finally:
            del os.environ["KIMI_CODE_BASE_URL"]
        kreq_ = []

        def kpost(req, timeout=10):
            kreq_.append((req.full_url, req.get_header("Authorization")))
            return 200, {"email": "kimi@example.com"} if req.full_url.endswith("/me") else KJ_
        seat_, em_ = fetch_kimi(1000, kh_, kpost)
        assert em_ == "kimi@example.com" and seat_["s"] == 0.25 and kreq_ == [("https://api.kimi.ai/coding/v1/usages", "Bearer T3"), ("https://api.kimi.ai/coding/v1/me", "Bearer T3")], kreq_
        for me_ in ((200, {"phone": {}}), (200, {"email": 5}), (500, None), (0, "URLError")):      # no address: the usage is still shown
            seat2_, em2_ = fetch_kimi(1000, kh_, lambda r, t=10: me_ if r.full_url.endswith("/me") else (200, KJ_))
            assert em2_ == ("" if me_[0] == 200 else None) and seat2_["s"] == 0.25, me_
        assert fetch_kimi(1000, kh_, lambda r, t=10: (500, None) if r.full_url.endswith("/usages") else 1 / 0)[1] is None      # /me is not asked
        assert fetch_kimi(1000, kh_, lambda r, t=10: (401, {}))[0] == {"ok": False, "note": KIMI_EXPIRED} and fetch_kimi(1000, kh_, lambda r, t=10: (500, None))[0]["note"] == "Kimi usage unavailable (HTTP 500)"
        assert fetch_kimi(1000, kh_, lambda r, t=10: (200, {"usages": {}}))[0]["note"] == "Kimi usage unavailable (unexpected response)"
        assert fetch_kimi(1000, kh_, lambda r, t=10: (0, "URLError"))[0]["note"] == "Kimi usage unavailable (network error (URLError))"
        assert fetch_kimi(10**10, kh_, kpost)[0] == {"ok": False, "note": KIMI_EXPIRED} and len(kreq_) == 2                  # an expired login is not sent
        kc_, kf_ = {}, os.path.join(cd_, "kimi-code.json")
        kread_ = lambda now, post: read_live("kimi", "kimi", lambda n: fetch_kimi(n, kh_, post), 300, now, True, kc_, lambda: kimi_login_stamp(kh_))
        for now_, post_ in ((1000, kpost), (1001, lambda r, t=10: (500, None)), (10**10, kpost)):      # read, then two reads that cannot ask
            kread_(now_, post_)
            assert kc_["emails"] == {"kimi": {"kimi": "kimi@example.com"}}, (now_, kc_)
        with open(kf_, "a") as fh:
            fh.write("\n")                                                                  # the file changed: maybe another account
        kread_(1002, lambda r, t=10: (500, None))
        assert kc_["emails"] == {"kimi": {}}, kc_
        kread_(1003, kpost)
        def switch_(r, t=10):
            with open(kf_, "a") as fh:
                fh.write("\n")                                                              # another login while the read is under way
            return 500, None
        kread_(1004, switch_)
        assert kc_["emails"] == {"kimi": {}}, kc_
        kread_(1005, kpost)
        kread_(1006, lambda r, t=10: (200, {"phone": {}}) if r.full_url.endswith("/me") else (200, KJ_))      # the same login now has no address
        assert kc_["emails"] == {"kimi": {}}, kc_
        kc_ = {"kimi": {"login": "s"}, "emails": {"kimi": {"kimi": "kimi@example.com"}}}
        with patch.dict(globals(), fetch_kimi=lambda now: ({"ok": False}, None), kimi_login_stamp=lambda: "s"):
            _live_kimi({}, kc_, 1003, True)                                                      # the sampler passes the stamp
        assert kc_["emails"]["kimi"], kc_
        for f_ in glob.glob(os.path.join(cd_, "*.json")):
            os.remove(f_)
        assert fetch_kimi(1000, kh_, kpost) == ({"ok": False, "note": KIMI_SIGNED_OUT}, None)                             # installed, never signed in
        nb_ = build([{"t": 5, "kimi": {"kimi": {"ok": False, "note": KIMI_SIGNED_OUT}}}], 9, {}, False, {})["providers"][0]
        assert nb_.get("signedOut") is True, nb_     # never signed in: the page hides its tab
        for pid_, note_ in (("gemini", GEMINI_NO_LOGIN), ("grok", GROK_SIGNED_OUT), ("muse", muse_seat({"ok": False, "error": MUSE_SIGNED_OUT}, 5)["note"])):
            assert build([{"t": 5, pid_: {pid_: {"ok": False, "note": note_}}}], 9, {}, False, {})["providers"][0].get("signedOut") is True, pid_     # each not-signed-in note, as the page gets it
        signed_out_ = [{"t": 1, "kimi": {"kimi": {"ok": True, "ts": 1, "email": "old@example.org"}}},
                       {"t": 2, "kimi": {"kimi": {"ok": False, "note": KIMI_SIGNED_OUT}}},
                       {"t": 3, "kimi": {"kimi": {"ok": False, "note": "offline"}}}]
        assert build(signed_out_[:2], 9, {}, False, {})["providers"][0].get("signedOut")
        assert "email" not in latest_of(signed_out_, "kimi")["kimi"]["kimi"]
        assert carry_good(signed_out_, "kimi") == signed_out_
        assert MUSE_SIGNED_OUT in SIGNED_OUT_NOTES
        fb_ = build([{"t": 5, "gemini": {"g": {"ok": False, "note": "Antigravity is running as administrator"}}}], 9, {}, False, {})["providers"][0]
        assert fb_["signed"] == 0 and "signedOut" not in fb_, fb_     # a reader that fails is not signed out: its tab and note stay
        assert nb_["id"] == "kimi" and nb_["accounts"][0]["ok"] is False and nb_["accounts"][0]["note"] == KIMI_SIGNED_OUT and nb_["loaded"] == 0 and nb_["signed"] == 0     # a signed-out Kimi has no accounts to count
        sb_ = build([{"t": 5, "s": {"A": {"ok": False, "note": "probe failed"}, "B": {"ok": True, "w": 0.1, "wr": 9999, "ts": 5}}}], 9, {"claude": {"A": "a@x.org"}}, False, {})["providers"][0]
        assert sb_["total"] == 2 and sb_["loaded"] == 1 and sb_["signed"] == 2 and "signedOut" not in sb_, sb_     # a real seat whose read failed (its address is known) still counts
    with tempfile.TemporaryDirectory() as kh2_:
        keep_which_ = shutil.which
        shutil.which = lambda n, *a, **k: None
        try:
            assert fetch_kimi(1, kh2_, kpost) == (None, None)                                                           # not installed: no seat, so no tab
        finally:
            shutil.which = keep_which_
    assert PROVIDERS["grok"][0] == "xAI" and PROVIDERS["gemini"][0] == "Gemini" and manifest()["name"] == manifest()["short_name"] == "Agent Dashboard" and "same xAI quota" in PROVIDER_NOTE["grok"]

    # A: history lines and the provider cache lose the retired cursor key, on disk
    global HIST, PCACHE, _SIG, CHILD_FLAGS, STARTED_AT
    with tempfile.TemporaryDirectory() as td:
        HIST, PCACHE, keep = os.path.join(td, "h.jsonl"), os.path.join(td, "p.json"), (HIST, PCACHE)
        try:
            with open(HIST, "w", encoding="utf-8") as fh:
                fh.write('{"t":9,"cursor":{"cursor":{"m":1}}}' + chr(10) + '{"t":5,"grok":{"grok":{"w":0.1}}}' + chr(10) + 'not json' + chr(10))
            with open(PCACHE, "w", encoding="utf-8") as fh:
                json.dump({"cursor": {"at": 1}, "emails": {"cursor": {"cursor": "c@x"}, "grok": {"grok": "g@x"}}}, fh)
            assert [h["t"] for h in load()] == [5, 9] and "cursor" not in open(HIST, encoding="utf-8").read()
            assert load_pcache() == {"emails": {"grok": {"grok": "g@x"}}}
        finally:
            HIST, PCACHE = keep

    # A: the history lock - a held lock makes the second writer wait, a dead owner's is released by the OS; nothing another process wrote is lost
    with tempfile.TemporaryDirectory() as td:
        keep, HIST = HIST, os.path.join(td, "h.jsonl")
        try:
            def raw(recs):      # another process's write: this one's signature does not see it
                with open(HIST, "w", encoding="utf-8") as fh:
                    fh.writelines(json.dumps(r) + chr(10) for r in recs)
            held, go = threading.Event(), threading.Event()
            def other():
                with hist_lock():
                    held.set()
                    go.wait(5)
                    with open(HIST, "a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"t": 1, "x": 1}) + chr(10))
            th = threading.Thread(target=other)
            th.start()
            held.wait(5)
            try:
                with hist_lock(wait=0.3):
                    raise AssertionError("got a held lock")
            except TimeoutError:
                pass
            threading.Timer(0.3, go.set).start()
            t0 = time.time()
            got = save([], {"t": 2, "x": 2}, 1000)
            th.join()
            assert time.time() - t0 >= 0.25 and [h["t"] for h in got] == [1, 2]
            assert [json.loads(x)["t"] for x in open(HIST, encoding="utf-8")] == [1, 2]
            # the OS releases the lock when its owner dies: a killed holder (our own child, by its pid) frees it at once, no stale-lock wait
            kid = subprocess.Popen([sys.executable, "-B", "-c", "import importlib.util, sys, time; s = importlib.util.spec_from_file_location('uh', sys.argv[1]); "
                                    "m = importlib.util.module_from_spec(s); s.loader.exec_module(m)\nwith m.file_lock(sys.argv[2]):\n print('held', flush=True); time.sleep(60)",
                                    os.path.abspath(__file__), HIST + ".lock"], stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, creationflags=CHILD_FLAGS)
            try:
                assert kid.stdout.readline().strip() == b"held"
                try:
                    with hist_lock(wait=0.3):
                        raise AssertionError("got a lock another process holds")
                except TimeoutError:
                    pass
            finally:
                kid.kill()
                kid.wait(10)
                kid.stdout.close()
            t0 = time.time()
            with hist_lock(wait=5):
                pass
            assert time.time() - t0 < 2
            # a backfill rewrites the file under a Store holding an older list: its next save keeps both
            mem = load()
            raw([{"t": 0, "b": 1, "s": {}}] + mem)
            got = save(mem, {"t": 3}, 1000)
            assert [json.loads(x)["t"] for x in open(HIST, encoding="utf-8")] == [0, 1, 2, 3] and [h["t"] for h in got] == [0, 1, 2, 3]
            # a one-shot sample that started later but saved first: this sample's older t still comes back in time order
            mem = load()
            raw(mem + [{"t": 9}])
            got = save(mem, {"t": 5}, 1000)
            assert [h["t"] for h in got] == [0, 1, 2, 3, 5, 9], [h["t"] for h in got]
            assert [h["t"] for h in load()] == [0, 1, 2, 3, 5, 9]
            # the daily prune re-reads the file even when the signature looks unchanged, so backfilled lines survive it
            NOW = 100 * DAY
            mem = [{"t": NOW - 40 * DAY}, {"t": NOW - DAY}]
            raw(mem[:1] + [{"t": NOW - 2 * DAY, "b": 1, "s": {}}] + mem[1:])
            _SIG = hist_sig()
            got = save(mem, {"t": NOW}, NOW)
            assert [json.loads(x)["t"] for x in open(HIST, encoding="utf-8")] == [NOW - 2 * DAY, NOW - DAY, NOW] == [h["t"] for h in got]
            # --backfill computes unlocked: a line the app appends meanwhile survives its write; rebuilt (b) lines are replaced,
            # and Claude's earlier ones are kept when the rotate log gives nothing
            raw([{"t": 10, "s": {}}, {"t": 11, "b": 1, "s": {}}, {"t": 12, "b": 1, "codex": {}}])
            g, stub = globals(), {"claude": None, "next": 20}
            def bc(real, days, now):
                with open(HIST, "a", encoding="utf-8") as fh:      # the app's sample, mid-computation
                    fh.write(json.dumps({"t": stub["next"], "s": {}}) + chr(10))
                stub["next"] += 1
                return stub["claude"]
            saved = g["backfill_claude"], g["import_rollouts"], g["say"]
            g["backfill_claude"], g["import_rollouts"], g["say"] = bc, lambda real, now, rebuilt: ([{"t": 13, "b": 1, "codex": {}}], {}), lambda *a: None
            try:
                backfill(7)
                assert [json.loads(x)["t"] for x in open(HIST, encoding="utf-8")] == [10, 11, 13, 20]
                stub["claude"] = [{"t": 14, "b": 1, "s": {}}]
                backfill(7)
                assert [json.loads(x)["t"] for x in open(HIST, encoding="utf-8")] == [10, 13, 14, 20, 21]
            finally:
                g["backfill_claude"], g["import_rollouts"], g["say"] = saved
        finally:
            HIST = keep

    # B: Gemini (Antigravity) from synthetic language-server JSON
    def cfg(label, frac, reset="2026-11-12T20:15:30Z"):
        q = {"resetTime": reset}
        if frac is not None:
            q["remainingFraction"] = frac
        return {"label": label, "quotaInfo": q}
    gj = {"userStatus": {"planStatus": {"planInfo": {"planName": "Pro"}}, "cascadeModelConfigData": {"clientModelConfigs": [
        cfg("Gemini 3.8 Flash (High)", 1.0), cfg("Gemini 3.8 Flash (Low)", 1.0),
        cfg("Claude Opus 5.5 (High)", 0.9), cfg("Claude Sonnet 5.5 (Medium)", 0.9), cfg("GPT-OSS 120B (Medium)", 0.9),
        {"label": "Some Model (no quota)"}, cfg("Gemini Drained", None), cfg("Claude Opus 5.5 (XHigh)", 0.9)]}}}
    g = parse_gemini(gj, 1000)
    rst = 1_794_514_530                                                     # 2026-11-12T20:15:30Z
    assert [g["n"][w] for w in g["n"]] == ["Gemini 3.8 Flash", "Pool 1", "Gemini Drained"], g["n"]           # a group of several models is a numbered pool
    f_id, c_id, d_id = g["n"]
    assert (g[f_id], g[c_id], g[d_id]) == (0.0, 0.1, 1.0) and g[c_id + "r"] == g[f_id + "r"] and g[c_id + "p"] == 18000, g
    assert g["plan"] == "Pro" and g["ts"] == 1000 and f_id == gemini_pool_id(["Gemini 3.8 Flash"]) and c_id == gemini_pool_id(["Claude Opus 5.5", "Claude Sonnet 5.5", "GPT-OSS 120B"])
    assert not re.search(r"(?i)claude|gpt|sonnet|opus", json.dumps(g["n"]))                                # no model of a pool is named, not even in its id
    gp = parse_gemini({"userStatus": {"cascadeModelConfigData": {"clientModelConfigs": [cfg("M1", 0.5), cfg("M2", 0.5), cfg("M3", 0.2), cfg("M4", 0.2), cfg("Solo", 0.7)]}}}, 1)
    assert sorted(gp["n"].values()) == ["Pool 1", "Pool 2", "Solo"], gp["n"]
    assert abs(g[c_id + "r"] - __import__("datetime").datetime(2026, 11, 12, 20, 15, 30, tzinfo=__import__("datetime").timezone.utc).timestamp()) == 0
    gj["userStatus"]["cascadeModelConfigData"]["clientModelConfigs"][2]["quotaInfo"]["resetTime"] = "2026-11-12T21:00:00Z"
    assert len(parse_gemini(gj, 1)["n"]) == 4                                 # a different reset is its own limit
    assert parse_gemini({"userStatus": {}}, 1) is None and parse_gemini(None, 1) is None and parse_gemini({"userStatus": {"cascadeModelConfigData": {"clientModelConfigs": []}}}, 1) is None
    # the account's address comes from the same GetUserStatus answer as the quota (never another application's idea of who is signed in)
    assert "email" not in g and "email" not in parse_gemini(gj, 1)
    assert parse_gemini(dict(gj, userStatus=dict(gj["userStatus"], email="ag@x.example")), 1)["email"] == "ag@x.example"
    for bad_ in ("", None, 5, ["a@b.c"]):
        assert "email" not in parse_gemini(dict(gj, userStatus=dict(gj["userStatus"], email=bad_)), 1), bad_
    procs = '[{"ProcessId":1,"CommandLine":"x.exe --a b --csrf_token tok1 --c","Ports":[4000,4001]},{"ProcessId":2,"CommandLine":"x.exe","Ports":[5]},{"ProcessId":3,"CommandLine":"--csrf_token t3","Ports":9},{"ProcessId":4,"CommandLine":"--csrf_token=t4","Ports":[7]}]'
    assert parse_ls_procs(procs) == [("tok1", [4000, 4001]), ("t3", [9]), ("t4", [7]), ("", [])] and parse_ls_procs("") == [] and parse_ls_procs("null") == []
    tried = []
    def fq(port, csrf):
        tried.append((port, csrf))
        return gj if port == 4001 else None
    assert read_gemini(7, lambda: parse_ls_procs(procs), fq)[0]["ts"] == 7 and tried == [(4000, "tok1"), (4001, "tok1")]
    assert read_gemini(7, lambda: [], fq) == (None, LS_OFF) and read_gemini(7, lambda: [("t", [1])], lambda p, c: None) == (None, LS_OFF)     # not running / no port answers
    # a malformed reply (BadStatusLine is an HTTPException, not an OSError) is that call's failure, not an exception out of it
    class BadOpener_:
        def open(self, *a_, **k_):
            raise sys.modules["http.client"].BadStatusLine("junk")      # `http` is a local name in selftest
    keep_bo_, keep_hm_ = urllib.request.build_opener, globals()["HOME"]
    try:
        urllib.request.build_opener = lambda *a_, **k_: BadOpener_()
        assert http_json(urllib.request.Request("http://127.0.0.1:9/")) == (0, "BadStatusLine") and query_ls(9, "t") is None
        with tempfile.TemporaryDirectory() as gh_:                                   # auth.json whose first value is not an object: not signed in, not a TypeError
            os.makedirs(os.path.join(gh_, ".grok"))
            open(os.path.join(gh_, ".grok", "auth.json"), "w").write('{"x": 1}')
            globals()["HOME"] = gh_
            assert fetch_grok(7) == ({"ok": False, "note": "not signed in to Grok: run grok to sign in"}, None)
    finally:
        urllib.request.build_opener, globals()["HOME"] = keep_bo_, keep_hm_
    # 4: a process (the IDE server or agy.exe) whose command line is empty/unreadable means it runs as administrator; nothing else is tried to read its token
    adm = '[{"ProcessId":9,"CommandLine":null,"Ports":[3]},{"ProcessId":10,"CommandLine":"","Ports":[]}]'
    assert parse_ls_procs(adm) == [(None, [])] and parse_ls_procs('{"ProcessId":9,"CommandLine":"  ","Ports":[3]}') == [(None, [])]
    assert parse_ls_procs('[{"ProcessId":9,"CommandLine":"agy.exe --hub","Ports":[3]}]') == [("", [])]              # readable but no token: nothing to ask, but it is running
    assert parse_ls_procs('[{"CommandLine":"a --csrf_token t","Ports":[]}]') == []                                  # a token but no port: dropped
    tried.clear()
    assert read_gemini(7, lambda: parse_ls_procs(adm), fq) == (None, LS_ADMIN) and tried == []
    assert read_gemini(7, lambda: parse_ls_procs('[' + adm[1:-1] + ',{"CommandLine":"x --csrf_token=t5","Ports":[4001]}]'), fq)[0]["ts"] == 7      # a readable server still wins
    # 1: agy.exe alone (readable command line, no token) -> the Antigravity-app note; with a hidden process the administrator note wins; with a tokened server that answers, the seat
    agy = '{"ProcessId":11,"CommandLine":"agy.exe --hub","Ports":[6]}'
    tried.clear()
    assert read_gemini(7, lambda: parse_ls_procs("[" + agy + "]"), fq) == (None, LS_AGY) and tried == []
    assert read_gemini(7, lambda: parse_ls_procs("[" + agy + "," + adm[1:-1] + "]"), fq) == (None, LS_ADMIN)
    assert read_gemini(7, lambda: parse_ls_procs("[" + agy + ',{"CommandLine":"x --csrf_token=t5","Ports":[4001]}]'), fq)[0]["ts"] == 7
    assert read_gemini(7, lambda: parse_ls_procs("[" + agy + ',{"CommandLine":"x --csrf_token=t5","Ports":[4000]}]'), fq) == (None, LS_AGY)       # server there but silent
    assert LS_ADMIN == "Antigravity is running as administrator, so its quota can't be read. Start it from a normal (non-admin) window."
    assert LS_AGY == "Open the Antigravity app to read Gemini quota (the agy CLI doesn't share it)" and LS_OFF == "Antigravity isn't running — open the Antigravity app to update" and "agy.exe" in LS_PS and "language_server_windows_x64.exe" in LS_PS and "Start-Process" not in LS_PS and "RunAs" not in LS_PS
    gh = [{"t": 1000 + 300 * i, "gemini": {"antigravity": dict(g, ts=1000 + 300 * i)}} for i in range(4)]
    gb = build(gh, 5000, {"gemini": {"antigravity": "me@x"}}, True, {"notes": {"gemini": {"antigravity": LS_OFF}}, "pnote": {"gemini": "Plan: Pro"}})["providers"][0]
    assert gb["id"] == "gemini" and gb["name"] == "Gemini" and gb["note"] == "Plan: Pro" and gb["total"] == gb["loaded"] == 1
    assert [x["label"] for x in gb["limits"]] == ["Gemini 3.8 Flash", "Pool 1", "Gemini Drained"]
    assert gb["accounts"][0]["email"] == "me@x" and gb["accounts"][0]["note"] == LS_OFF and gb["accounts"][0]["readAt"] == 1900
    assert gb["limits"][1]["seats"][0]["period"] == 18000 and gb["limits"][1]["now"] == 90.0
    gh = [dict(h, t=rst - 3600 + 300 * i) for i, h in enumerate(gh)]
    gb = build(gh, rst - 2000, {}, True, {})["providers"][0]
    assert gb["limits"][1]["now"] == 90.0 and gb["limits"][1]["seats"][0]["reset"] == rst and gb["accounts"][0]["note"] == ""
    nr = build([{"t": 5, "gemini": {"antigravity": {"ok": False, "note": LS_ADMIN}}}], 9, {}, False, {})["providers"][0]
    assert nr["loaded"] == 0 and nr["limits"] == [] and nr["accounts"][0]["note"] == LS_ADMIN
    # a failed Gemini read after good ones is recorded (sample writes ok False); the dashboard still shows the last good reading, with the failure as the account's note
    gf = build(gh[:4] + [{"t": 2200, "gemini": {"antigravity": {"ok": False, "note": LS_OFF}}}], 2400, {}, False, {})["providers"][0]
    assert gf["loaded"] == 1 and gf["limits"][1]["now"] == 90.0 and gf["accounts"][0]["note"] == LS_OFF and gf["accounts"][0]["readAt"] == 1900, gf["accounts"]
    # ... and past CARRY_MAX the failure is a break for the burn, like Claude's: a 48 h outage's use must not land in the one step after recovery
    GR = 1_700_000_000 + 40 * WEEK

    def gg(t, u):
        return {"t": t, "gemini": {"antigravity": {"n": {"g1": "Flash"}, "g1": u, "g1r": GR, "g1p": WEEK, "ts": t}}}
    go_ = [gg(GR - 30 * WEEK + i * 300, 0.1) for i in range(144)] + [{"t": GR - 30 * WEEK + 43200 + i * 300, "gemini": {"antigravity": {"ok": False, "note": "x"}}} for i in range(576)]         + [gg(GR - 30 * WEEK + 216000 + i * 300, 0.6) for i in range(6)]
    gl_ = build(go_, go_[-1]["t"], {}, False, {})["providers"][0]["limits"][0]
    assert gl_["burn"]["3"] == 0.0, gl_["burn"]
    gbr_ = [gg(GR - 30 * WEEK + i * 300, 0.1) for i in range(144)] + [gg(GR - 30 * WEEK + 216000 + i * 300, 0.6) for i in range(6)]      # the same history with no failure records: bridged
    assert (build(gbr_, gbr_[-1]["t"], {}, False, {})["providers"][0]["limits"][0]["burn"]["3"] or 0) > 0       # the control: with nothing recorded for the outage the recovery reading is joined to the last good one (that read 1.0 here)

    # D: Codex history from rollout logs (synthetic ~/.codex)
    from datetime import datetime, timezone
    N = 1_800_000_000
    def iso(t):
        return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.123Z")
    def tc(t, wk=None, h5=None, lid="codex"):
        rl = {"limit_id": lid, "primary": None, "secondary": None}
        if h5:
            rl["primary"] = {"used_percent": h5[0], "window_minutes": 300, "resets_at": h5[1]}
        if wk:
            rl["secondary" if h5 else "primary"] = {"used_percent": wk[0], "window_minutes": 10080, "resets_at": wk[1]}
        return json.dumps({"timestamp": iso(t), "type": "event_msg", "payload": {"type": "token_count", "rate_limits": rl}})
    def roll(path, lines, mtime):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(chr(10).join(lines) + chr(10))
        os.utime(path, (mtime, mtime))
    WA, WB = N + 400_000, N + 500_000                                   # A's and B's weekly resets
    with tempfile.TemporaryDirectory() as td:
        for lab in "AB":
            os.makedirs(os.path.join(td, "homes", lab))
        roll(os.path.join(td, "homes", "A", "sessions", "2026", "11", "rollout-a.jsonl"), [
            tc(N - 7200, wk=(10, WA)), "not json {", json.dumps({"timestamp": iso(N), "payload": {"type": "agent_message"}}),
            tc(N - 7200 + 100, wk=(11, WA)),                              # same 5-minute bucket: one record
            tc(N - 3600, wk=(20, WA), h5=(5, N - 3000)), tc(N - 1800, wk=(21, WA), h5=(9, N - 3000), lid="premium")], N - 100)
        roll(os.path.join(td, "homes", "B", "sessions", "rollout-b.jsonl"), [tc(N - 3000, wk=(40, WB))], N - 100)
        roll(os.path.join(td, "homes", "B", "sessions", "rollout-old.jsonl"), [tc(N - 40 * 86400, wk=(1, 5))], N - 40 * 86400)
        roll(os.path.join(td, "sessions", "2026", "11", "rollout-act.jsonl"), [
            tc(N - 2500, wk=(25, WA + 60)),                               # within 120 s of A's reset -> A
            tc(N - 2400, wk=(45, WB - 119)),                              # -> B
            tc(N - 2300, wk=(1, N + 123_456)),                            # matches nobody: skipped
            tc(N - 2200, wk=(99, WA + 500)),                              # 500 s off: skipped
            tc(N - 2100, wk=(26, WA + 90_000 - 40), h5=(3, N - 2000))], N - 100)    # matches only the active-login cache for seat A below
        put(td, "rate-limits-1.json", {"fetchedAt": 1, "identityKey": "seat:A", "accountEmail": "a@x",
                                       "primary": {"usedPercent": 1, "windowDurationMins": 10080, "resetsAt": WA + 90_000}})
        lg_ = [{"t": N - 2450, "codex": {"A": {"ok": False, "lg": N - 2450}}}]      # A changed account: the reset in its older log lines is no longer A's, so the active login's later use is not either
        ta_ = os.path.join(td, "sessions", "2026", "11", "rollout-act2.jsonl")
        roll(ta_, [tc(N - 1000, wk=(77, WA + 60))], N - 100)
        assert import_rollouts([], N, False, 0, td)[0][-1]["codex"]["A"]["w"] == 0.77
        assert import_rollouts(lg_, N, False, 0, td)[1]["A"] == (5, N - 7200)      # the event before the change (N - 2500) is still A's
        assert not any(t == N - 1000 for t, _, _ in codex_events(td, N, 0, {}, {"A": N - 2450}))
        os.remove(ta_)
        ev = codex_events(td, N, 0, {"w": {WA + 90_000: {"A"}}})
        got = [(t - N, s_) for t, s_, _ in ev]
        assert got == [(-7200, "A"), (-7100, "A"), (-3600, "A"), (-3000, "B"), (-2500, "A"), (-2400, "B"), (-2100, "A")], got
        assert all(t >= N - 35 * 86400 for t, _, _ in ev)                  # the 40-day-old file was never read
        assert ev[0][2] == {"w": (0.10, WA, WEEK)} and ev[2][2]["s"] == (0.05, N - 3000, 18000) and "premium" not in str(ev)
        recs, per = import_rollouts([], N, True, 0, td)
        assert per == {"A": (5, N - 7200), "B": (2, N - 3000)}, per
        assert all(r["b"] == 1 for r in recs) and [r["t"] for r in recs] == sorted(r["t"] for r in recs)
        assert len({r["t"] // 300 for r in recs}) == len(recs)                  # one record per 5 minutes
        assert recs[0]["codex"] == {"A": {"w": 0.11, "wr": WA, "wp": WEEK, "ts": N - 7100}}, recs[0]   # the later of the two in the bucket
        last = recs[-1]["codex"]
        assert last["B"]["w"] == 0.45 and last["A"]["w"] == 0.26 and last["A"]["s"] == 0.03 and last["A"]["wr"] == WA + 90_000 - 40, last   # carried forward, per seat
        b2 = next(r for r in recs if r["t"] // 300 == (N - 3000) // 300)
        assert set(b2["codex"]) == {"A", "B"} and b2["codex"]["A"]["w"] == 0.2
        # a recorded point is never overwritten; sampler imports are recorded, not rebuilt; the mtime watermark skips old files
        taken = [{"t": N - 3600, "codex": {"A": {"w": 0.5}}}]
        recs2, _ = import_rollouts(taken, N, False, 0, td)
        assert len(recs2) == len(recs) - 1 and all("b" not in r and r["t"] // 300 != (N - 3600) // 300 for r in recs2)
        assert import_rollouts([], N, False, N - 50, td)[0] == [] and import_rollouts([], N, False, N - 200, td)[1]["B"][0] == 2
        # after a sampling gap only A is active in the logs: B keeps its last recorded reading (refreshed by a newer record), never vanishes
        ph = [{"t": N - 1000, "codex": {"A": {"w": 0.1, "ts": N - 1000}, "B": {"w": 0.4, "wr": N + 9, "ts": N - 1000}}},
              {"t": N + 200, "codex": {"A": {"w": 0.1, "ts": N - 1000}, "B": {"w": 0.5, "wr": N + 9, "ts": N + 200}}}]
        pr = rollout_records([(N, "A", {"w": (0.2, N + 99, WEEK)}), (N + 400, "A", {"w": (0.3, N + 99, WEEK)})], set(), False, ph)
        assert [r["t"] for r in pr] == [N, N + 400] and [set(r["codex"]) for r in pr] == [{"A", "B"}] * 2
        assert [r["codex"]["B"]["w"] for r in pr] == [0.4, 0.5] and [r["codex"]["A"]["w"] for r in pr] == [0.2, 0.3]
        # a coalesced record can carry a measurement newer than its own time: an event older than that never replaces it, and other seats' events still land
        po = [{"t": N - 1000, "codex": {"A": {"w": 0.9, "wr": N + 99, "wp": WEEK, "ts": N + 500}}}]
        pw = rollout_records([(N, "A", {"w": (0.2, N + 99, WEEK)}), (N + 10, "B", {"w": (0.4, N + 99, WEEK)})], set(), False, po)
        assert pw and all(r["codex"]["A"]["w"] == 0.9 and r["codex"]["A"]["ts"] == N + 500 for r in pw), pw       # A's older event (ts N) never wins
        assert pw[-1]["codex"]["B"]["w"] == 0.4 and pw[-1]["codex"]["B"]["ts"] == N + 10, pw                       # B is unaffected
        # the newest event lands in a bucket a sample already holds: no record for it, but with carry the current sample still gets it
        ev_ = [(N, "A", {"w": (0.1, N + 99, WEEK)}), (N + 120, "A", {"w": (0.2, N + 99, WEEK)})]
        tk_ = {(N + 120) // BUCKET5}
        assert all(r["codex"]["A"]["w"] != 0.2 for r in rollout_records(ev_, tk_, False))
        cr_ = rollout_records(ev_, tk_, False, carry=True)
        assert cr_[-1].get("carry") and cr_[-1]["codex"]["A"]["w"] == 0.2 and not any(r.get("carry") for r in cr_[:-1])
        got_ = newest_codex({"t": N + 400, "codex": {"A": {"ts": N + 10, "w": 0.1}}}, [], cr_)["codex"]["A"]
        assert got_["w"] == 0.2 and got_["ts"] == N + 120, got_
        assert rollout_records(ev_, set(), False, carry=True)[-1].get("carry") is None      # nothing to carry when the bucket is free
        pz = [r for r in import_rollouts([{"t": N - 3600, "codex": {"Z": {"w": 0.7, "ts": N - 3600}}}], N, False, 0, td)[0] if r["t"] > N - 3600]
        assert pz and all(r["codex"]["Z"] == {"w": 0.7, "ts": N - 3600} for r in pz)                     # the import passes the history in
        # imported records feed the dashboard: pooled weekly history per seat, and a codex-only newest record does not hide Claude
        hh = sorted([{"t": N - 9000, "s": {"X": {"w": 0.1, "wr": N + 9999}}}] + recs, key=lambda h: h["t"])
        cb = build(hh, N, {}, False, {})
        assert [p["id"] for p in cb["providers"]] == ["claude", "codex"] and cb["providers"][1]["limits"][0]["hist"][0][2] == 1
        # newest_codex: a seat keeps its newest measurement; a stale cache value never wins over the logs or an earlier sample
        rec_ = {"t": N + 9, "codex": {"A": {"ts": N - 100, "w": 0.1}, "B": {"ts": N - 10, "w": 0.5}, "C": {"ok": False, "note": "no usage cached yet"}}}
        hist_ = [{"t": N - 50, "codex": {"A": {"ts": N - 60, "w": 0.6}, "B": {"ts": N - 40, "w": 0.4}, "C": {"ts": N - 40, "w": 0.3}}}]
        new_ = [{"t": N - 30, "codex": {"A": {"ts": N - 30, "w": 0.7}}}]
        got_ = newest_codex(json.loads(json.dumps(rec_)), hist_, new_)["codex"]
        assert got_["A"] == {"ts": N - 30, "w": 0.7} and got_["B"] == {"ts": N - 10, "w": 0.5} and got_["C"] == rec_["codex"]["C"], got_
        assert newest_codex({"t": 1}, hist_, new_) == {"t": 1}
        # a note-only seat takes the newest reading among `new` (the carry record included) and drops its note/ok; an earlier record never fills it
        rec_ = {"t": N + 9, "codex": {"C": {"ok": False, "note": "no usage cached yet"}, "D": {"ok": False, "note": "no saved login on this PC"}}}
        nn_ = [{"t": N - 30, "codex": {"C": {"ts": N - 30, "w": 0.7, "wr": N + 99, "wp": WEEK}}}, {"t": N - 20, "codex": {"C": {"ts": N - 20, "w": 0.8, "wr": N + 99, "wp": WEEK}}}]
        got_ = newest_codex(json.loads(json.dumps(rec_)), hist_, nn_)["codex"]
        assert got_["C"] == {"ts": N - 20, "w": 0.8, "wr": N + 99, "wp": WEEK} and got_["D"] == rec_["codex"]["D"], got_      # D: nothing in `new` for it, hist ignored
        assert newest_codex(json.loads(json.dumps(rec_)), hist_, [])["codex"] == rec_["codex"]       # C has a newer hist record, yet stays a note
        cd_ = [{"t": N - 10, "codex": {"D": {"ok": False, "note": "no saved login on this PC", "ts": N - 10}}}, {"t": N - 5, "codex": {"D": {"ts": N - 5}}}]
        assert newest_codex(json.loads(json.dumps(rec_)), hist_, cd_)["codex"]["D"] == rec_["codex"]["D"]       # a note carried forward into `new` (or a bare ts) is not a measurement: D keeps its note
        assert newest_codex(json.loads(json.dumps(rec_)), hist_, nn_[::-1])["codex"]["C"]["w"] == 0.8             # the newest of `new`, whatever its order
        mr_ = {"t": N + 9, "codex": {"C": {"ts": N - 60, "w": 0.3, "wr": N + 99, "wp": WEEK, "banked": 2}}}
        nt_ = [{"t": N - 1, "codex": {"C": {"ok": False, "note": "no usage cached yet", "ts": N - 1}}}]
        assert newest_codex(json.loads(json.dumps(mr_)), nt_, nt_)["codex"]["C"] == mr_["codex"]["C"]          # a carried note with a newer ts (in `new` or in history) does not wipe a reading
        cn_ = build([dict(rec_, codex={"C": got_["C"]})], N + 9, {}, False, {})["providers"][0]["accounts"]
        assert cn_[0]["ok"] and cn_[0]["note"] == "" and cn_[0]["windows"], cn_       # the reading shows on the page
        # the desktop app's page does not carry the meta refresh (removing the tag in script does not cancel the reload the browser already scheduled)
        assert '<meta http-equiv="refresh"' not in page_html({"app": True}) and '<meta http-equiv="refresh"' not in page_html({"app": False}) and '<meta http-equiv="refresh"' not in page_html({})
        assert "setInterval(() => location.reload(), 300000)" in page_html({"app": False}) and "loadData(true)" in page_html({"app": True})       # the app polls /api/data; a page opened from its file reloads itself
        calls_, keep_ = [], (sample, load, save)                                        # the one-shot run (no --serve): sample first, then load, then reconcile
        try:
            globals()["sample"] = lambda now, force=False: calls_.append("sample") or {"t": N + 9, "codex": {"A": {"ts": N - 100, "w": 0.1}}}
            globals()["load"] = lambda: calls_.append("load") or [{"t": N - 50, "codex": {"A": {"ts": N - 60, "w": 0.6}}}]
            globals()["save"] = lambda h, rec, now: calls_.append(rec) or h
            one_shot(N + 9)
        finally:
            globals()["sample"], globals()["load"], globals()["save"] = keep_
        assert calls_[:2] == ["sample", "load"] and calls_[2]["codex"]["A"] == {"ts": N - 60, "w": 0.6}, calls_
        # the maximum over every record: a later record holding an older measurement does not hide an earlier record's newer one
        got_ = newest_codex({"t": N, "codex": {"A": {"ts": N - 900, "w": 0.1}}}, [{"t": N - 50, "codex": {"A": {"ts": N - 40, "w": 0.9}}},
                                                                         {"t": N - 10, "codex": {"A": {"ts": N - 500, "w": 0.5}}}])["codex"]
        assert got_["A"] == {"ts": N - 40, "w": 0.9}, got_
        # a newer log record carries only its usage-window fields: the cache's banked count (the credit was spent elsewhere: 0) is not
        # replaced by the banked 1 that rollout_records copied forward from an older record
        WK_, F_, T_ = 604800, N - 600, N - 300
        hb_ = [{"t": N - 1200, "codex": {"A": {"ts": N - 1260, "w": 0.30, "wr": N + WK_, "wp": WK_, "banked": 1, "bankedList": [{"title": "x", "expiresAt": N}]}}}]
        nb_ = rollout_records([(T_, "A", {"w": (0.35, N + WK_, WK_)})], set(), False, hb_)
        assert nb_[0]["codex"]["A"]["banked"] == 1, nb_                                       # the premise: the log record is built on the old sample
        got_ = newest_codex({"t": N, "codex": {"A": {"ts": F_, "w": 0.32, "wr": N + WK_, "wp": WK_, "banked": 0, "bankedList": []}}}, hb_, nb_)["codex"]["A"]
        assert got_["w"] == 0.35 and got_["ts"] == T_ and got_["banked"] == 0 and got_["bankedList"] == [], got_
        # a seat removed from Codex (absent from a later sampled record) is not carried into the records imported after it; an imported ("b") record that lacks a seat does not drop it
        rm_ = [{"t": N - 900, "codex": {"A": {"ts": N - 900, "w": 0.1, "wr": N + 99, "wp": WEEK}, "B": {"ts": N - 900, "w": 0.4, "wr": N + 99, "wp": WEEK}}},
               {"t": N - 600, "codex": {"A": {"ts": N - 600, "w": 0.1, "wr": N + 99, "wp": WEEK}}}]
        rm_r_ = rollout_records([(N - 300, "A", {"w": (0.2, N + 99, WEEK)})], set(), False, rm_)
        assert rm_r_ and all(set(r["codex"]) == {"A"} for r in rm_r_), rm_r_
        rm_r_ = rollout_records([(N - 300, "A", {"w": (0.2, N + 99, WEEK)})], set(), False, [rm_[0], dict(rm_[1], b=1)])
        assert rm_r_ and set(rm_r_[0]["codex"]) == {"A", "B"}, rm_r_
        # a seat's state seeded from a note-only record (ok False + note, stamped with a ts) loses both when an event measures it: the record holds the
        # reading, and newest_codex (which ignores a failed read) seeds the sample from it
        hn_ = [{"t": N - 700, "codex": {"C": {"ok": False, "note": "no usage cached", "ts": N - 700}}}]
        nn_ = rollout_records([(N - 300, "C", {"w": (0.4, N + WK_, WK_)})], set(), False, hn_)
        assert nn_ and nn_[0]["codex"]["C"]["w"] == 0.4 and "ok" not in nn_[0]["codex"]["C"] and "note" not in nn_[0]["codex"]["C"], nn_
        got_ = newest_codex({"t": N, "codex": {"C": {"ok": False, "note": "no usage cached"}}}, hn_, nn_)["codex"]["C"]
        assert got_["w"] == 0.4 and got_["ts"] == N - 300 and "ok" not in got_ and "note" not in got_, got_
        # Z-suffixed timestamps parse on every Python 3.10+ (3.10's fromisoformat rejects the Z)
        assert _fromiso("2026-11-12T20:15:30Z") == _fromiso("2026-11-12T20:15:30+00:00") and _fromiso("2026-11-12T20:15:30.123z").microsecond == 123000 and _fromiso("2026-11-12T20:15:30.123456789Z").microsecond == 123456
        # a fraction of any length reads the same on Python 3.10: short ones are padded, long ones trimmed; _iso (the cedar ends_at) goes through the same reader
        assert [_norm_iso(x) for x in ("2026-11-12T20:15:30.5Z", "2026-11-12T20:15:30.12345Z", "2026-11-12T20:15:30.123456789Z", "2026-11-12T20:15:30Z", "2026-11-12T20:15:30.5-05:00")] == [
            "2026-11-12T20:15:30.500000+00:00", "2026-11-12T20:15:30.123450+00:00", "2026-11-12T20:15:30.123456+00:00", "2026-11-12T20:15:30+00:00", "2026-11-12T20:15:30.500000-05:00"] and _norm_iso(7) == 7
        assert _fromiso("2026-11-12T20:15:30.5Z").microsecond == 500000 and _fromiso("2026-11-12T20:15:30.12345Z").microsecond == 123450 and _fromiso("2026-11-12T20:15:30.5+02:00").microsecond == 500000
        assert _iso("2026-11-12T20:15:30.5Z") == _iso("2026-11-12T20:15:30Z") == _iso("2026-11-12T20:15:30.12345Z") == _iso("2026-11-12T20:15:30.123456789Z") == int(_fromiso("2026-11-12T20:15:30Z").timestamp())
        assert _iso("2026-11-12T20:15:30.5Z") is not None and _iso("nonsense") is None
        assert parse_grok({"config": {"currentPeriod": {"start": "2026-11-01T00:00:00Z", "end": "2026-12-01T00:00:00Z"}, "creditUsagePercent": 5}})["w"] == 0.05
        # no seats folder: read_claude gives no Claude data instead of raising, so the other providers are still sampled
        keep_root_ = ROOT
        globals().update(ROOT=os.path.join(td, "no-such-seats-folder"))
        try:
            assert read_claude() == {}
        finally:
            globals().update(ROOT=keep_root_)
        # render writes through a temp file of its own and leaves none behind, on success or failure
        rd_ = os.path.join(td, "render-dir")
        os.makedirs(rd_)
        keep_out_, real_ph_ = OUT, page_html
        globals().update(OUT=os.path.join(rd_, "page.html"))
        try:
            render({"x": 1})
            assert os.listdir(rd_) == ["page.html"], os.listdir(rd_)
            globals()["page_html"] = lambda d: 1 / 0
            try:
                render({})
            except ZeroDivisionError:
                pass
            assert os.listdir(rd_) == ["page.html"], os.listdir(rd_)
        finally:
            globals().update(OUT=keep_out_, page_html=real_ph_)
        # the sampler's import: nothing on the first run (sets the watermark), then only files modified since, recorded (not b), merged in time order
        keep, HIST, PCACHE = (HIST, PCACHE), os.path.join(td, "h.jsonl"), os.path.join(td, "p.json")
        try:
            st = Store.__new__(Store)
            st.hist, _SIG = [{"t": N - 5000, "s": {}}, {"t": N, "s": {}}], None     # the fake Store's list stands for the unwritten file
            st.import_codex(N + 20, td)
            assert st.hist == [{"t": N - 5000, "s": {}}, {"t": N, "s": {}}] and load_pcache()["codex_import"] == N + 20 and not os.path.exists(HIST)
            roll(os.path.join(td, "homes", "A", "sessions", "rollout-new.jsonl"), [tc(N + 5, wk=(30, WA))], N + 30)
            st.import_codex(N + 40, td)
            assert [h["t"] for h in st.hist] == [N - 5000, N, N + 5] and "b" not in st.hist[2] and st.hist[2]["codex"]["A"]["w"] == 0.3
            assert [json.loads(x)["t"] for x in open(HIST, encoding="utf-8")] == [N + 5] and load_pcache()["codex_import"] == N + 40
            st.import_codex(N + 60, td)
            assert len(st.hist) == 3
            with open(HIST, "a", encoding="utf-8") as fh:     # a --backfill's line, unseen by this process: the next import takes the file as it is
                fh.write(json.dumps({"t": N - 9000, "b": 1, "s": {}}) + chr(10))
            roll(os.path.join(td, "homes", "A", "sessions", "rollout-new2.jsonl"), [tc(N + 400, wk=(40, WA))], N + 500)
            st.import_codex(N + 600, td)
            assert [h["t"] for h in st.hist] == [N - 9000, N + 5, N + 400]
            # take(): the logs' newer reading wins over this tick's stale cache value, and no imported point lands on the sample's bucket
            roll(os.path.join(td, "homes", "A", "sessions", "rollout-take.jsonl"), [tc(N + 700, wk=(70, WA))], N + 710)
            keep_s, real_time = sample, time.time
            orig_rr = st.read_rollouts
            st.lock, st.rebuild = threading.RLock(), lambda now: None
            st.read_rollouts = lambda now, cdir=None, rec=None, **kw: orig_rr(now, td, rec, **kw)
            try:
                globals()["sample"] = lambda now, **kw: {"t": int(now), "codex": {"A": {"ts": N - 7000, "w": 0.1, "wr": WA, "wp": WEEK}}}
                time.time = lambda: N + 1000
                st.take(only=set())
            finally:
                globals()["sample"], time.time = keep_s, real_time
            zs = [h for h in st.hist if "codex" in h]
            assert zs[-1]["t"] == N + 1000 and zs[-1]["codex"]["A"]["w"] == 0.7, zs[-2:]
            assert len({h["t"] // BUCKET5 for h in zs}) == len(zs)
            # the tick that first sees a change of account: the active login, still on the old account, logs in the same second, and the home's older log lines show the same reset
            keep_h_, ta_ = list(st.hist), os.path.join(td, "sessions", "rollout-chg.jsonl")
            for lg_, want_ in ((None, 0.82), (N + 1400, None)):
                st.hist = [{"t": N - 9000, "codex": {"A": {"ts": N - 9000, "w": 0.1, "wr": WA, "wp": WEEK}}}]
                roll(os.path.join(td, "homes", "A", "sessions", "rollout-chg.jsonl"), [tc(N + 1390, wk=(70, WA))], N + 1400)
                roll(ta_, [tc(N + 1400, wk=(82, WA))], N + 1401)
                sd_ = dict({"ok": False, "note": "no usage cached yet"}, **({"lg": lg_} if lg_ else {}))
                try:
                    with patch.dict(globals(), sample=lambda now, **kw: {"t": int(now), "codex": {"A": dict(sd_)}}, save=lambda h, r, n: h + [r]):
                        time.time = lambda: N + 1400.5
                        with patch.object(st, "append_rollouts", lambda new_: None), patch.object(st, "mark_import", lambda now_: None):
                            st.take(only=set())
                finally:
                    time.time = real_time
                assert st.hist[-1]["codex"]["A"].get("w") == want_, st.hist[-1]
            os.remove(ta_)
            os.remove(os.path.join(td, "homes", "A", "sessions", "rollout-chg.jsonl"))
            st.hist = keep_h_
            # a newer log reading inside the sample's own 5-minute bucket is not lost: the cache says 20 %, the log 60 % -> the sample says 60 %
            T_ = (N + 3000) // BUCKET5 * BUCKET5 + 200
            roll(os.path.join(td, "homes", "A", "sessions", "rollout-same.jsonl"), [tc(T_ - 100, wk=(60, WA))], T_ - 90)
            try:
                globals()["sample"] = lambda now, **kw: {"t": int(now), "codex": {"A": {"ts": T_ - 150, "w": 0.2, "wr": WA, "wp": WEEK}}}
                time.time = lambda: T_
                st.take(only=set())
            finally:
                globals()["sample"], time.time = keep_s, real_time
            zs = [h for h in st.hist if "codex" in h]
            assert zs[-1]["t"] == T_ and zs[-1]["codex"]["A"]["w"] == 0.6 and zs[-1]["codex"]["A"]["ts"] == T_ - 100, zs[-2:]
            assert len({h["t"] // BUCKET5 for h in zs}) == len(zs) and load_pcache()["codex_import"] == T_
            # a log reading between two samples, in the bucket the earlier sample already holds: the next sample still gets it (carry), never saved itself
            K_ = (T_ + 900) // BUCKET5 * BUCKET5 + 20
            stale_ = {"ts": K_ - 500, "w": 0.2, "wr": WA, "wp": WEEK}
            try:
                globals()["sample"] = lambda now, **kw: {"t": int(now), "codex": {"A": dict(stale_)}}
                time.time = lambda: K_
                st.take(only=set())
                roll(os.path.join(td, "homes", "A", "sessions", "rollout-between.jsonl"), [tc(K_ + 60, wk=(65, WA))], K_ + 61)
                time.time = lambda: K_ + BUCKET5
                st.take(only=set())
            finally:
                globals()["sample"], time.time = keep_s, real_time
            zs = [h for h in st.hist if "codex" in h]
            assert zs[-1]["t"] == K_ + BUCKET5 and zs[-1]["codex"]["A"]["w"] == 0.65 and zs[-1]["codex"]["A"]["ts"] == K_ + 60, zs[-2:]
            with open(HIST, encoding="utf-8") as fh:
                assert not any(json.loads(l).get("carry") for l in fh if l.strip()), "a carry record was saved"
            # a failed save leaves the watermark where it was
            wm_ = load_pcache()["codex_import"]
            keep_save = save
            try:
                globals()["sample"] = lambda now, **kw: {"t": int(now), "codex": {"A": dict(stale_)}}
                globals()["save"] = lambda *a, **k: (_ for _ in ()).throw(TimeoutError("history lock"))
                time.time = lambda: K_ + 2 * BUCKET5
                try:
                    st.take(only=set())
                    assert False, "save did not raise"
                except TimeoutError:
                    pass
            finally:
                globals()["sample"], globals()["save"], time.time = keep_s, keep_save, real_time
            assert load_pcache()["codex_import"] == wm_, "the watermark moved past a sample that was not saved"
            keep_ir = import_rollouts
            try:
                globals()["sample"] = lambda now, **kw: {"t": int(now), "codex": {"A": dict(stale_)}}
                globals()["import_rollouts"] = lambda *a, **k: (_ for _ in ()).throw(OverflowError("cannot convert float infinity to integer"))
                time.time = lambda: K_ + 3 * BUCKET5
                st.take(only=set())
            finally:
                globals()["sample"], globals()["import_rollouts"], time.time = keep_s, keep_ir, real_time
            assert st.hist[-1]["t"] == K_ + 3 * BUCKET5 and load_pcache()["codex_import"] == wm_, "a failed import moved the watermark"
            keep_lp, fails_ = load_pcache, st._import_fails                 # a provider cache that cannot be read now: the watermark is unknown, so nothing is imported or marked
            def lp_(strict=False):
                if strict:
                    raise PcacheError("busy")
                return {}
            try:
                globals()["load_pcache"] = lp_
                assert st.read_rollouts(K_ + 4 * BUCKET5) is None and st._import_fails == fails_      # not counted as a failed import
            finally:
                globals()["load_pcache"] = keep_lp
            assert load_pcache()["codex_import"] == wm_, "an unreadable cache moved the watermark"
            try:                                                    # an import that keeps failing stops pinning the watermark after IMPORT_RETRIES
                globals()["import_rollouts"] = lambda *a, **k: (_ for _ in ()).throw(OverflowError("x"))
                got_ = [st.read_rollouts(K_ + 3 * BUCKET5, mark=False) for _ in range(IMPORT_RETRIES - 1)]
            finally:
                globals()["import_rollouts"] = keep_ir
            assert got_[:-1] == [None] * (IMPORT_RETRIES - 2) and got_[-1] == [] and st._import_fails == 0, got_
            try:                                                    # a good import in between starts the count again
                globals()["import_rollouts"] = lambda *a, **k: (_ for _ in ()).throw(OverflowError("x"))
                st.read_rollouts(K_ + 3 * BUCKET5, mark=False)
                globals()["import_rollouts"] = lambda *a, **k: ([], None)
                st.read_rollouts(K_ + 3 * BUCKET5, mark=False)
                globals()["import_rollouts"] = lambda *a, **k: (_ for _ in ()).throw(OverflowError("x"))
                got_ = [st.read_rollouts(K_ + 3 * BUCKET5, mark=False) for _ in range(IMPORT_RETRIES - 1)]
            finally:
                globals()["import_rollouts"] = keep_ir
            assert got_ == [None] * (IMPORT_RETRIES - 1), got_
            st._import_fails = 0
            bl_ = os.path.join(tempfile.mkdtemp(), "r.jsonl")       # one non-finite line is skipped; the good line beside it still counts
            ln_ = lambda r: json.dumps({"timestamp": "2026-11-13T10:00:00Z", "payload": {"type": "token_count", "rate_limits": {"primary": {"window_minutes": 300, "used_percent": 40, "resets_at": r}}}})
            with open(bl_, "w", encoding="utf-8") as fh:
                fh.write(ln_(1e999).replace("Infinity", "1e999") + chr(10) + ln_(float("nan")) + chr(10) + ln_(1800000000) + chr(10)
                         + ln_(1800000000).replace('"used_percent": 40', '"used_percent": NaN') + chr(10)
                         + ln_(1800000000).replace('"window_minutes": 300', '"window_minutes": NaN') + chr(10))
            ev_ = list(rollout_events(bl_))
            assert len(ev_) == 1 and list(ev_[0][1].values())[0][1] == 1800000000, ev_
            import builtins                                         # a log that cannot be opened: skipped by default, but an import must see the failure (retried, watermark kept)
            cd_ = tempfile.mkdtemp(); os.makedirs(os.path.join(cd_, "sessions"))
            sh_ = shutil.copy(bl_, os.path.join(cd_, "sessions", "rollout-p.jsonl"))
            real_open_ = builtins.open
            def deny_(exc):
                def op_(f, *a, **k):
                    if str(f) == sh_:
                        raise exc
                    return real_open_(f, *a, **k)
                return op_
            try:
                builtins.open = deny_(PermissionError(13, "locked"))
                assert list(rollout_events(sh_)) == []
                try:
                    list(rollout_events(sh_, strict=True)); raise SystemExit("strict rollout_events swallowed a PermissionError")
                except PermissionError:
                    pass
                try:
                    codex_events(cd_, time.time(), 0, {}); raise SystemExit("codex_events swallowed a PermissionError")
                except PermissionError:
                    pass
                builtins.open = deny_(FileNotFoundError(2, "gone"))
                assert list(rollout_events(sh_, strict=True)) == [] and codex_events(cd_, time.time(), 0, {}) == []      # deleted since listed: genuinely gone
            finally:
                builtins.open = real_open_
            assert len(list(rollout_events(sh_, strict=True))) == 1
            wk_ = lambda u, r, i: json.dumps({"timestamp": "2026-11-13T10:00:00Z", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": i, "output_tokens": 5}},
                                                "rate_limits": {"primary": {"window_minutes": 10080, "used_percent": u, "resets_at": r}}}})
            with open(bl_, "a", encoding="utf-8") as fh:
                fh.write(wk_(float("nan"), 1800000000, 10) + chr(10) + wk_(20, 1e999, 10).replace("Infinity", "1e999") + chr(10) + wk_(20, 1800000000, float("nan")) + chr(10)
                         + wk_(20, 1800000000, 10) + chr(10))
            tk_ = rollout_tokens(bl_)                                # the token parser reads the same lines, weekly window included
            assert all(v_ is None or math.isfinite(v_) for r_ in tk_ for v_ in r_[2:]), tk_
            assert any(r_[2] == 20 and r_[3] == 1800000000 and r_[4] == 15 for r_ in tk_), tk_
            assert parse_grok({"config": {"currentPeriod": {"start": "2026-11-01T00:00:00Z", "end": "2026-12-01T00:00:00Z"}, "creditUsagePercent": "NaN"}}) is None
            assert finite({"a": float("nan"), "b": [float("inf"), 1.5], "c": {"d": float("-inf"), "e": 2}}) == {"b": [None, 1.5], "c": {"e": 2}}
            assert codex_seat_from_read({"primary": {"used_percent": 30, "resets_at": 1800000000}, "secondary": {"used_percent": "NaN", "resets_at": 1}}, 5)["sp"] == 18000
            lone_ = codex_seat_from_read({"primary": {"used_percent": 5, "resets_at": 9}, "secondary": {"used_percent": None, "resets_at": None}}, 5)   # the script's real shape for a lone window
            assert lone_.get("w") == 0.05 and lone_.get("wp") == WEEK and "s" not in lone_, lone_
            # a point already on disk (a failed earlier append, a --backfill) is not appended twice
            n_ = len(st.hist)
            dup_ = {"t": K_ + 3 * BUCKET5 + 40, "codex": {"A": {"ts": K_ + 3 * BUCKET5 + 40, "w": 0.66}}}
            with open(HIST, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(dup_) + chr(10))
            keep_rr2 = st.read_rollouts
            try:
                globals()["sample"] = lambda now, **kw: {"t": int(now), "codex": {"A": dict(stale_)}}
                st.read_rollouts = lambda now, cdir=None, rec=None, **kw: [dict(dup_)]
                time.time = lambda: K_ + 4 * BUCKET5
                st.take(only=set())
            finally:
                globals()["sample"], time.time = keep_s, real_time
                st.read_rollouts = keep_rr2
            with open(HIST, encoding="utf-8") as fh:
                ts_ = [json.loads(l)["t"] for l in fh if l.strip()]
            assert ts_.count(dup_["t"]) == 1, ts_[-4:]
        finally:
            HIST, PCACHE = keep
        # an active-login event inside SLOP of two seats' resets is skipped, of one seat's is that seat's
        roll(os.path.join(td, "sessions", "rollout-amb.jsonl"), [tc(N - 100, wk=(7, WA + 25))], N - 50)
        def amb(known):
            return [(t, s_) for t, s_, _ in codex_events(td, N, N - 60, known) if t == N - 100]
        assert amb({"w": {WA: {"A"}, WA + 50: {"B"}}}) == [] and amb({"w": {WA: {"A"}, WA + 500: {"B"}}}) == [(N - 100, "A")]

    # E: the drift file shows in the blob only when it lists differing files; the 6-hourly check runs the script once per interval
    assert "drift" not in build([], 5, {}, False, {"drift": None}) and "drift" not in build([], 5, {}, False, {"drift": {"checked": 1, "ref": "r", "differing": []}})
    assert build([], 5, {}, False, {"drift": {"checked": 1, "ref": "r", "differing": ["a.ps1", "b.py"]}})["drift"] == {"n": 2, "names": ["a.ps1", "b.py"], "checked": 1}
    assert build([], 5, {}, False, {"drift": {"ref": "r", "differing": ["a"]}})["drift"]["checked"] is None
    # B: CPU priority. Every child is started with CHILD_FLAGS; this process lowers itself to Idle in main(), and --serve raises it and CHILD_FLAGS to Below Normal
    with open(__file__, encoding="utf-8-sig") as fh:     # -sig: a live copy an editor saved with a BOM must still parse below
        own_src = fh.read()
    flags = re.findall("creation" + r"flags=([^,)\n]+)", own_src)
    assert len(flags) >= 6 and set(flags) <= {"CHILD_FLAGS", "DETACH_FLAGS", "DETACH_FLAGS | BREAKAWAY_FLAG"} and sum(x.startswith("DETACH_FLAGS") for x in flags) == 3 and DETACH_FLAGS & CHILD_FLAGS == CHILD_FLAGS, flags
    assert re.search(r'def serve\(port, wait=0, ready_file=None\):\n    """[^\n]*\n[^\n]*"""\n    note = raise_priority\(\)\n    if note:\n        applog\(note\)\n', own_src)      # --serve raises itself first and logs where it ended up; raise_priority is asserted below
    # popen_detached: the replacement server asks to leave the task's job object; a job that forbids breakaway refuses, and it is started again without the flag
    bf_, calls_ = BREAKAWAY_FLAG, []

    def fake_popen_(argv, **kw):
        calls_.append(kw["creationflags"])
        if kw["creationflags"] & 0x01000000:
            raise PermissionError("[WinError 5] Access is denied")
        return "kid"
    globals()["BREAKAWAY_FLAG"] = 0x01000000
    try:
        assert popen_detached(["x"], fake_popen_) == "kid" and calls_ == [DETACH_FLAGS | 0x01000000, DETACH_FLAGS], calls_
        assert "could not be started outside the task's job (" in open(APPLOG).read() and "Access is denied" in open(APPLOG).read()
        calls_.clear()
        assert popen_detached(["x"], lambda argv, **kw: (calls_.append(kw["creationflags"]), "ok")[1]) == "ok" and calls_ == [DETACH_FLAGS | 0x01000000]      # allowed: one start, with the flag
        log_len_ = len(open(APPLOG).read())
        try:
            popen_detached(["x"], lambda argv, **kw: (_ for _ in ()).throw(FileNotFoundError("no python")))
            assert False
        except FileNotFoundError:
            pass                                                                                           # refused both ways: restart() sees the OSError and keeps this server
        assert len(open(APPLOG).read()) == log_len_, open(APPLOG).read()[log_len_:]                        # ... and nothing is logged here: "could not be started outside the task's job" would blame the breakaway for an error that is not its
        globals()["BREAKAWAY_FLAG"] = 0
        calls_.clear()
        assert popen_detached(["x"], fake_popen_) == "kid" and calls_ == [DETACH_FLAGS]                    # no such flag here (not Windows): started once
    finally:
        globals()["BREAKAWAY_FLAG"] = bf_
    assert (BREAKAWAY_FLAG == 0x01000000) == (os.name == "nt")
    # .server-pid: the server records itself (pid, start time, port), a clean exit removes it only while it is still its own, a replacement's is left alone
    with tempfile.TemporaryDirectory() as spd_:
        sp_ = os.path.join(spd_, ".server-pid-8787")
        write_server_pid(8787, sp_)
        d_ = json.load(open(sp_))
        assert d_["pid"] == os.getpid() and d_["port"] == 8787 and abs(d_["started"] - time.time()) < 60 and not os.path.exists(sp_ + ".tmp")
        clear_server_pid(8787, sp_)
        assert not os.path.exists(sp_)
        json.dump({"pid": os.getpid() + 1, "started": 1, "port": 8787}, open(sp_, "w"))
        clear_server_pid(8787, sp_)
        assert json.load(open(sp_))["pid"] == os.getpid() + 1                                              # a replacement server's record survives the old one's exit
        open(sp_, "w").write("not json")
        clear_server_pid(8787, sp_)                                                                        # unreadable: left alone, no error
        clear_server_pid(8787, os.path.join(spd_, "missing"))
        assert server_pid_path(8787) == os.path.join(STATE, ".server-pid-8787") and server_pid_path(8788) != server_pid_path(8787)      # one file per port
        # the rename is tried three times when it is refused (an installer reading the file at that moment): the third try lands; a fourth refusal is logged, nothing is raised
        real_replace_, real_sleep_, n_replace_ = os.replace, time.sleep, []
        def flaky_replace_(a_, b_, fails_=2):
            n_replace_.append(1)
            if len(n_replace_) <= fails_:
                raise PermissionError("in use")
            return real_replace_(a_, b_)
        os.replace, time.sleep = flaky_replace_, lambda s_: None
        try:
            write_server_pid(8787, sp_)
            assert len(n_replace_) == 3 and json.load(open(sp_))["pid"] == os.getpid() and not os.path.exists(sp_ + ".tmp")
            n_replace_.clear()
            os.remove(sp_)
            os.replace = lambda a_, b_: (n_replace_.append(1), (_ for _ in ()).throw(PermissionError("in use")))
            write_server_pid(8787, sp_)
            assert len(n_replace_) == 3 and not os.path.exists(sp_)
        finally:
            os.replace, time.sleep = real_replace_, real_sleep_
    srv_src_ = __import__("inspect").getsource(serve)
    assert srv_src_.index("srv = server_class()") < srv_src_.index("write_server_pid(port)") < srv_src_.index("srv.serve_forever()") < srv_src_.index("        clear_server_pid(port)"), "serve(): record after the bind, remove on exit"
    assert srv_src_.index("write_server_pid(port)") < srv_src_.index("clear_update_hold()") < srv_src_.index("threading.Thread(target=sampler"), "serve(): the update hold is cleared once the server is up (bound and recorded), before the sampler starts"
    assert "clear_update_hold(3)" in __import__("inspect").getsource(Store.auto_update), "the sampler's auto_update retries the clear, with a short lock wait"
    import ast
    callers = [fn.name for fn in ast.walk(ast.parse(own_src)) if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
               for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "raise_priority"]
    n_calls = sum(1 for n in ast.walk(ast.parse(own_src)) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "raise_priority")
    assert sorted(callers) == ["selftest", "serve"] and n_calls == 2, (callers, n_calls)     # only serve() and this selftest call it: one-shot runs stay Idle
    if os.name == "nt":
        k = _kernel32()
        me, was = k.GetCurrentProcess(), k.GetPriorityClass(k.GetCurrentProcess())
        try:
            assert k.SetPriorityClass(me, 0x20)                     # Normal first, so Idle below is this code's doing, not inherited
            lower_priority()
            assert k.GetPriorityClass(me) == IDLE_PRIORITY_CLASS
            assert k.SetPriorityClass(me, 0x20)
            r = subprocess.run([sys.executable, "-c", "import ctypes as c; k = c.WinDLL('kernel32'); k.GetCurrentProcess.restype = c.c_void_p; "
                                "k.GetPriorityClass.argtypes = (c.c_void_p,); print(k.GetPriorityClass(k.GetCurrentProcess()))"],
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=60, creationflags=CHILD_FLAGS)
            assert int(r.stdout) == IDLE_PRIORITY_CLASS, r
            flags_was, th = CHILD_FLAGS, k.GetCurrentThread()
            th_was = k.GetThreadPriority(th)
            try:
                assert k.SetThreadPriority(th, -2)                    # THREAD_PRIORITY_LOWEST: raise_priority must lift the thread too
                started, STARTED_AT = STARTED_AT, None
                try:
                    lower_priority()                                  # as main() does first: it must record what it found before dropping to Idle
                    assert STARTED_AT == (0x20, -2), STARTED_AT
                    note = raise_priority()
                finally:
                    STARTED_AT = started
                assert note == "serve priority: class 0x4000, thread 0 (started at class 0x20, thread -2)", note    # the launch values, not Idle; 0x40 here means a task still at 10
                assert k.GetPriorityClass(me) == BELOW_NORMAL_PRIORITY_CLASS and CHILD_FLAGS == 0x08004000, hex(CHILD_FLAGS)
                assert k.GetThreadPriority(th) == THREAD_PRIORITY_NORMAL
            finally:
                CHILD_FLAGS = flags_was
                k.SetThreadPriority(th, th_was)
        finally:
            k.SetPriorityClass(me, was)
    with tempfile.TemporaryDirectory() as td:
        keep, PCACHE = PCACHE, os.path.join(td, "p.json")
        try:
            mark = os.path.join(td, "ran.txt")
            st = Store.__new__(Store)
            st.lock = threading.RLock()
            assert not st.drift_check(1000 * DRIFT_EVERY, td, [sys.executable])                       # no rotator-sync.py next to us: nothing runs
            open(os.path.join(td, "rotator-sync.py"), "w").write("import sys;open(%r,'a').write(' '.join(sys.argv[1:]) + chr(10))" % mark)
            assert st.drift_check(1000 * DRIFT_EVERY, td, [sys.executable]) and open(mark).read() == "--check --quiet --state " + os.path.join(STATE, ".rotator-drift.json") + chr(10)
            assert not st.drift_check(1000 * DRIFT_EVERY + DRIFT_EVERY - 1, td, [sys.executable]) and open(mark).read().count("--check") == 1
            assert st.drift_check(1000 * DRIFT_EVERY + DRIFT_EVERY, td, [sys.executable]) and open(mark).read().count("--check") == 2
            assert not st.drift_check(1000 * DRIFT_EVERY + DRIFT_EVERY + 5, td, [sys.executable]) and st.drift_check(1000 * DRIFT_EVERY + DRIFT_EVERY + 5, td, [sys.executable], force=True)     # force ignores the interval and passes no --fetch (rotator-sync itself still fetches when its last fetch is over 6 h old; the recovery check after a timed-out update passes --no-fetch, below)
            assert open(mark).read().count("--check") == 3 and "--fetch" not in open(mark).read()
            assert st.drift_check(1000 * DRIFT_EVERY + DRIFT_EVERY + 5, td, [sys.executable], force=True, fetch=True)
            runs_ = open(mark).read().splitlines()
            assert runs_[-1] == "--check --quiet --fetch --state " + os.path.join(STATE, ".rotator-drift.json") and not any("--fetch" in r for r in runs_[:-1])      # only Check now (fetch=True) makes the check fetch (rotator-sync skips a fetch under 6 h old); the sampler's own check and a bare force do not
            # an older rotator-sync that does not know --fetch exits 2 (argparse): the check runs again without it, once
            td2_ = os.path.join(td, "old")
            os.makedirs(td2_)
            mark2_ = os.path.join(td, "ran-old.txt")
            open(os.path.join(td2_, "rotator-sync.py"), "w").write("import sys;a=sys.argv[1:];open(%r,'a').write(' '.join(a) + chr(10));sys.exit(2 if '--fetch' in a else 0)" % mark2_)
            assert st.drift_check(500 * DRIFT_EVERY, td2_, [sys.executable], force=True, fetch=True)
            old_runs_ = open(mark2_).read().splitlines()
            assert len(old_runs_) == 2 and "--fetch" in old_runs_[0] and "--fetch" not in old_runs_[1] and old_runs_[1].startswith("--check --quiet --state "), old_runs_
            assert st.drift_check(500 * DRIFT_EVERY + 1, td2_, [sys.executable], force=True) and len(open(mark2_).read().splitlines()) == 3      # no --fetch asked: no retry
            # `out` receives rotator-sync's output, stderr included
            td3_ = os.path.join(td, "rec")
            os.makedirs(td3_)
            open(os.path.join(td3_, "rotator-sync.py"), "w").write("import sys;sys.stderr.write('rotator-sync: recovered an interrupted update: 1 file(s) put back; restore by hand: x.py' + chr(10))")
            got_ = []
            assert st.drift_check(500 * DRIFT_EVERY, td3_, [sys.executable], force=True, out=got_) and update_notes(got_[0]) == ["rotator-sync: recovered an interrupted update: 1 file(s) put back; restore by hand: x.py"]
            # nofetch (the recovery check): --no-fetch, and not --fetch; an older rotator-sync that exits 2 on it is run again without it
            assert st.drift_check(501 * DRIFT_EVERY, td, [sys.executable], force=True, nofetch=True)
            assert open(mark).read().splitlines()[-1] == "--check --quiet --no-fetch --state " + os.path.join(STATE, ".rotator-drift.json")
            open(os.path.join(td2_, "rotator-sync.py"), "w").write("import sys;a=sys.argv[1:];open(%r,'a').write(' '.join(a) + chr(10));sys.exit(2 if '--no-fetch' in a else 0)" % mark2_)
            n_old_ = len(open(mark2_).read().splitlines())
            assert st.drift_check(502 * DRIFT_EVERY, td2_, [sys.executable], force=True, nofetch=True)
            old_runs_ = open(mark2_).read().splitlines()[n_old_:]
            assert len(old_runs_) == 2 and "--no-fetch" in old_runs_[0] and "--no-fetch" not in old_runs_[1] and old_runs_[1].startswith("--check --quiet --state "), old_runs_
            # a check killed at its time limit: what it printed before is not lost (bytes, as run_bounded raises them)
            run_was_ = globals()["run_bounded"]

            def hung_(argv, timeout, **kw):
                raise subprocess.TimeoutExpired(argv, timeout, "caf\u00e9 out".encode("utf-8"), b"rotator-sync: recovered an interrupted update: 1 file(s) put back; restore by hand: x.py\n\xff")
            globals()["run_bounded"] = hung_
            try:
                got_ = []
                assert st.drift_check(503 * DRIFT_EVERY, td3_, [sys.executable], force=True, nofetch=True, out=got_) and len(got_) == 1
                assert "caf\u00e9 out" in got_[0] and update_notes(got_[0]) == ["rotator-sync: recovered an interrupted update: 1 file(s) put back; restore by hand: x.py"], got_
                globals()["run_bounded"] = lambda argv, timeout, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(argv, timeout))
                got_ = []
                assert st.drift_check(504 * DRIFT_EVERY, td3_, [sys.executable], force=True, nofetch=True, out=got_) and got_ == []      # a hang that printed nothing leaves `out` empty: "did not complete"
            finally:
                globals()["run_bounded"] = run_was_
            assert st.drift_failed_at and not st.update_info()["differing"] and st.update_info()["fetchFailed"]
            # a failed check leaves a log line and its reason, and runs again after DRIFT_RETRY; a check that worked waits DRIFT_EVERY (#143)
            log_was_, said_, t_ = globals()["applog"], [], 504 * DRIFT_EVERY
            globals()["applog"] = said_.append
            try:
                assert st.update_info()["checkFailed"] and st.update_info()["fetchError"] == "it did not finish within 120 s"
                assert not st.drift_check(t_ + DRIFT_RETRY - 1, td3_, [sys.executable])
                bad_ = os.path.join(td, "bad")
                os.makedirs(bad_)
                open(os.path.join(bad_, "rotator-sync.py"), "w").write("import sys;print('first');sys.stderr.write('no clone for a@x.org.' + chr(10));sys.exit(3)")
                assert st.drift_check(t_ + DRIFT_RETRY, bad_, [sys.executable]) and said_ == ["update check failed: exit code 3: no clone for [email]"], said_
                assert st.update_info()["fetchError"] == "exit code 3: no clone for [email]"
                assert st.drift_check(t_ + 2 * DRIFT_RETRY, bad_, [os.path.join(td, "no-such-python")]) and said_[1].startswith("update check failed: it could not be started ("), said_
                assert st.drift_check(t_ + 3 * DRIFT_RETRY, td3_, [sys.executable]) and len(said_) == 2 and not st.update_info()["checkFailed"]
                assert not st.drift_check(t_ + 3 * DRIFT_RETRY + DRIFT_EVERY - 1, td3_, [sys.executable])
            finally:
                globals()["applog"] = log_was_
            assert st.drift_check(505 * DRIFT_EVERY, td3_, [sys.executable], force=True) and st.drift_failed_at is None
            # update_info: what the Settings page's Updates section shows
            keep_st_, keep_chk_ = globals()["STATE"], globals()["in_checkout"]
            globals()["STATE"], globals()["in_checkout"] = td, lambda here=None: False
            try:
                dp_ = os.path.join(td, ".rotator-drift.json")
                open(dp_, "w").write(json.dumps({"checked": 1234, "ref": "origin/main abc1234", "differing": []}))
                ui_ = st.update_info()
                assert ui_["installed"] == "abc1234" and ui_["differing"] == [] and ui_["checked"] == 1234 and ui_["checkout"] is False and ui_["auto"] is autoupdate_enabled()
                assert ui_["fetchFailed"] is False and ui_["fetched"] is None and ui_["fetchError"] == "" and ui_["fetchFailedAt"] is None
                open(dp_, "w").write(json.dumps({"checked": 1234, "fetched": 1200, "fetchFailed": True, "fetchFailedAt": 1230, "fetchError": "Could not resolve host: github.com sk-ant-abc123", "ref": "origin/main abc1234", "differing": []}))
                ui_ = st.update_info()
                assert ui_["fetchFailed"] is True and ui_["fetched"] == 1200 and ui_["fetchFailedAt"] == 1230 and ui_["fetchError"] == "Could not resolve host: github.com [redacted]"
                open(dp_, "w").write(json.dumps({"checked": 5, "ref": "origin/main def5678", "differing": ["a.py", "b.ps1"]}))
                ui_ = st.update_info()
                assert ui_["installed"] == "" and ui_["differing"] == ["a.py", "b.ps1"]            # files differ: the matching commit is not known
                with pcache_txn() as c_:
                    c_["updated"] = {"at": 9, "sha": "0011223", "restart": False}
                assert st.update_info()["installed"] == "0011223" and st.update_info()["done"]["at"] == 9
                os.remove(dp_)
                assert st.update_info()["checked"] is None
            finally:
                globals()["STATE"], globals()["in_checkout"] = keep_st_, keep_chk_
            # both child runs go through run_bounded (a grandchild holding the pipe must not hold the sampler): a recorder in its place sees each call and its deadline
            real_rb_, seen_rb_ = globals()["run_bounded"], []

            def rb_rec_(argv, timeout, **kw):
                seen_rb_.append((argv, timeout))
                raise subprocess.TimeoutExpired(argv, timeout)           # a hung child: both callers must absorb it
            globals()["run_bounded"] = rb_rec_
            try:
                assert st.drift_check(1000 * DRIFT_EVERY + 3 * DRIFT_EVERY, td, [sys.executable]) and seen_rb_[-1][1] == 120 and seen_rb_[-1][0][-4:] == ["--check", "--quiet", "--state", os.path.join(STATE, ".rotator-drift.json")]
                if os.name == "nt":
                    assert ls_probe() == [] and seen_rb_[-1][1] == 30 and seen_rb_[-1][0][0] == "powershell"
            finally:
                globals()["run_bounded"] = real_rb_
        finally:
            PCACHE = keep

    # 4: Codex Apply reset - seat validation, the script lookup (a missing script hides the action), outcome mapping, the two script calls
    homes = ["A", "B", "Cc"]
    cb = [{"t": 1794500000, "codex": {"A": {"w": 0.3, "wr": 1794700000, "wp": WEEK, "ts": 1794500000, "banked": 1, "bankedList": []}}}]
    assert valid_seat("A", homes) and valid_seat("Cc", homes)
    assert not any(valid_seat(x, homes) for x in ("a", "AB", "", "A ", "A/../B", "D", None, 5, ["A"], "A\n", "..", "A;B"))
    # a Claude seat is any folder holding token.txt: digits, "_" and "-" are fine, but never a path, a dot or a space
    cs_ = ["A", "Work1", "work-1", "a_b"]
    assert all(valid_claude_seat(x, cs_) for x in cs_) and not valid_claude_seat("Work2", cs_) and not valid_claude_seat("work-2", cs_)
    odd_ = ["A/..", "..", "a b", "", "a.b", "a\tb"]
    assert not any(valid_claude_seat(x, cs_ + odd_) for x in odd_ + [None, 5, ["A"]])
    with tempfile.TemporaryDirectory() as td:
        cfg, scr = os.path.join(td, "rotator.local.json"), os.path.join(td, "redeem.py")
        open(scr, "w").write("")
        assert redeem_script(os.path.join(td, "none.json")) is None                                                   # no config: no redeem script, no button
        # the Codex usage command Refresh runs: from the config only, by file type, nothing when unset or missing
        cu = os.path.join(td, "codex-usage.ps1")
        open(cu, "w").write("")
        open(cfg, "w").write(json.dumps({"codexUsageScript": cu, "codexUsageArgs": ["--usage", "--refresh"]}))
        assert codex_usage_argv(cfg) == ["pwsh", "-NoProfile", "-NonInteractive", "-File", cu, "--usage", "--refresh"]
        open(cfg, "w").write(json.dumps({"codexUsageScript": scr}))
        assert codex_usage_argv(cfg) == PY + [scr]
        for bad in ({}, {"codexUsageScript": os.path.join(td, "nope.ps1")}, {"codexUsageScript": cu, "codexUsageArgs": "--usage"}, {"codexUsageScript": 5}):
            open(cfg, "w").write(json.dumps(bad))
            assert codex_usage_argv(cfg) is None, bad
        assert codex_usage_argv(os.path.join(td, "missing.json")) is None
        cb_ = [{"t": 1, "codex": {"A": {"ts": 1, "w": 0.1}}}]
        assert build(cb_, 5, {}, False, {"codexRefresh": False})["providers"][0]["note"] == CODEX_NO_REFRESH
        assert "note" not in build(cb_, 5, {}, False, {"codexRefresh": True})["providers"][0] and "note" not in build(cb_, 5, {}, False, {})["providers"][0]
        seen_ = []

        class P_:
            def __init__(self, slow):
                self.slow, self.returncode = slow, None

            def wait(self, timeout=None):
                seen_.append(timeout)
                if self.slow and timeout is not None:
                    raise subprocess.TimeoutExpired("x", timeout)
                self.returncode = 0
                return 0

        def pp(slow):
            def f(argv, **kw):
                seen_.append((argv, kw))
                return P_(slow)
            return f
        assert run_codex_usage(["c"], pp(False)) == (None, None) and seen_[0][1]["creationflags"] == CHILD_FLAGS and seen_[1] == SWITCH_TIMEOUT
        err_, p_ = run_codex_usage(["c"], pp(True))
        assert err_ is None and isinstance(p_, P_) and p_.returncode is None                     # still running: handed back, never killed
        assert "could not run: OSError" in run_codex_usage(["c"], lambda argv, **kw: (_ for _ in ()).throw(OSError()))[0]
        fail_ = type("F_", (), {"wait": lambda self, timeout=None: 3})
        assert "failed (exit 3)" in run_codex_usage(["c"], lambda argv, **kw: fail_())[0] and run_codex_usage(["c"], lambda argv, **kw: fail_())[1] is None   # a failed exit is reported, not "updated"
        wst = Store.__new__(Store)
        wst.refreshing, took = threading.Lock(), []
        wst.take = lambda force=False: took.append(force)
        wst.refreshing.acquire()
        wst.codex_usage_wait(p_)
        assert p_.returncode == 0 and took == [True] and not wst.refreshing.locked() and seen_[-1] is None     # waited with no limit, sampled, lock back
        wst.refreshing.acquire()
        wst.codex_usage_wait(type("Failed", (), {"wait": lambda self: 3, "returncode": 3})())
        assert "exit 3" in wst.codex_refresh_error and not wst.refreshing.locked()
        # /api/refresh with a Codex command still running: even when the request's own sample fails, the Codex lock is held until the command ends (the other providers' are not)
        gate_ = threading.Event()

        class Slow_:
            returncode = None

            def wait(self, timeout=None):
                gate_.wait(10)
                self.returncode = 0
        rst = Store.__new__(Store)
        rst.lock, rst.refreshing, rst.blob = threading.RLock(), threading.Lock(), {}
        boom_ = []

        def take_(force=False):
            boom_.append(force)
            if len(boom_) == 1:
                raise RuntimeError("sample failed")
        rst.take = take_
        keep_r = {k: globals()[k] for k in ("codex_usage_argv", "run_codex_usage", "probe_claude", "refresh_live")}
        rsrv = __import__("http.server").server.ThreadingHTTPServer(("127.0.0.1", 0), __import__("http.server").server.BaseHTTPRequestHandler)
        rport = rsrv.server_address[1]
        rsrv.RequestHandlerClass = make_handler(rst, rport)
        threading.Thread(target=rsrv.serve_forever, daemon=True).start()
        try:
            globals().update(codex_usage_argv=lambda cfg=None: ["codex-usage"], run_codex_usage=lambda argv, popen=None: (None, Slow_()), probe_claude=lambda: 0, refresh_live=lambda pid, now: None)
            cn_ = __import__("http.client").client.HTTPConnection("127.0.0.1", rport, timeout=10)
            cn_.request("POST", "/api/refresh", b"", {"Host": "127.0.0.1:%d" % rport, "X-Quota-App": "1"})
            st_ = cn_.getresponse().status
            cn_.close()
            time.sleep(0.3)
            assert st_ == 500 and rst.plock("codex").locked() and not rst.plock("claude").locked() and not rst.plock("grok").locked()      # the sample failed, the Codex command still runs: only its lock stays
            assert not rst.refreshing.locked() and rst.refresh_running()
            gate_.set()
            end_ = time.time() + 5
            while rst.plock("codex").locked() and time.time() < end_:
                time.sleep(0.02)
            assert not rst.plock("codex").locked() and not rst.refresh_running() and len(boom_) == 2      # the command ended: the waiter sampled again and gave the lock back
        finally:
            globals().update(keep_r)
            rsrv.shutdown()
            rsrv.server_close()
        # A3: providers refresh AT ONCE (the wall clock is the slowest, not the sum), each under its own lock; a body {"provider": id} refreshes one
        import http.client as hc_
        pst = Store.__new__(Store)
        pst.lock, pst.refreshing, pst.blob = threading.RLock(), threading.Lock(), {"providers": []}
        pcalls_ = []
        pst.take = lambda force=False, only=None: pcalls_.append(("take", force)) or {"providers": [1]}

        def prov_(pid, now):
            pcalls_.append(pid)
            time.sleep(0.4)
        keep_p = {k: globals()[k] for k in ("probe_claude", "refresh_live", "codex_usage_argv")}
        psrv = __import__("http.server").server.ThreadingHTTPServer(("127.0.0.1", 0), __import__("http.server").server.BaseHTTPRequestHandler)
        pport = psrv.server_address[1]
        psrv.RequestHandlerClass = make_handler(pst, pport)
        threading.Thread(target=psrv.serve_forever, daemon=True).start()

        def post_(body, host=None, path="/api/refresh"):
            cn = hc_.HTTPConnection("127.0.0.1", pport, timeout=20)
            cn.request("POST", path, body, {"Host": host or "127.0.0.1:%d" % pport, "X-Quota-App": "1", "Content-Type": "application/json"})
            r = cn.getresponse()
            out = (r.status, r.read())
            cn.close()
            return out
        try:
            globals().update(probe_claude=lambda: (time.sleep(0.4), pcalls_.append("claude"), 0)[2], refresh_live=prov_, codex_usage_argv=lambda cfg=None: None)
            t0_ = time.time()
            st_, body_ = post_(b"")
            took_ = time.time() - t0_
            assert st_ == 200 and sorted(c for c in pcalls_ if c != ("take", False)) == sorted(["claude", "grok", "muse", "kimi", "gemini"]) and pcalls_[-1] == ("take", False), pcalls_
            assert took_ < 1.8, took_                                      # five providers of 0.4 s each: in parallel, not one after another (that would be 2.0 s or more); loose enough for a slow shared runner
            assert not pst.refresh_running()
            pcalls_.clear()
            st_, body_ = post_(json.dumps({"provider": "grok"}).encode())                        # one provider: the others are not read
            assert st_ == 200 and pcalls_ == ["grok", ("take", False)], pcalls_
            pcalls_.clear()
            assert post_(json.dumps({"provider": "nope"}).encode())[0] == 400 and post_(b"{bad")[0] == 400 and not pcalls_
            for bad_ in ([], ["grok"], {}, "", 0, 7):                                                    # not a provider id: refused, never "refresh everything" or a TypeError
                assert post_(json.dumps({"provider": bad_}).encode())[0] == 400, bad_
            assert not pcalls_
            assert post_(b"", host="evil.example")[0] == 403 and not pcalls_
            # per-provider locks: a provider already refreshing is left to that run; the others still refresh
            pst.plock("grok").acquire()
            st_, body_ = post_(b"")
            assert st_ == 200 and "grok" not in pcalls_ and "gemini" in pcalls_, pcalls_
            pcalls_.clear()
            assert post_(json.dumps({"provider": "grok"}).encode())[0] == 409 and not pcalls_                  # the one asked for is busy
            pst.plock("grok").release()
            # a switch or reset running refuses a refresh, and a refresh running refuses them
            pst.refreshing.acquire()
            assert post_(b"")[0] == 409 and not pcalls_
            pst.refreshing.release()
            pst.plock("kimi").acquire()
            keep_tg_ = globals()["switch_targets"]
            globals()["switch_targets"] = lambda *a, **k: {"claude": {"app": ["A"]}}
            try:
                assert post_(json.dumps({"provider": "claude", "role": "app", "seat": "A"}).encode(), path="/api/switch")[0] == 409 and not pst.refreshing.locked()      # a provider refreshing: refused, lock given back
            finally:
                globals()["switch_targets"] = keep_tg_
            pst.plock("kimi").release()
            # one provider failing does not stop the others or the rebuild
            globals().update(refresh_live=lambda pid, now: 1 / 0 if pid == "muse" else pcalls_.append(pid))
            pcalls_.clear()
            assert post_(b"")[0] == 200 and "gemini" in pcalls_ and pcalls_[-1] == ("take", False) and "muse failed: ZeroDivisionError" in open(APPLOG).read()
        finally:
            globals().update(keep_p)
            psrv.shutdown()
            psrv.server_close()
        # a refresh of one provider: the real take() and sample() read only that provider's live source; a stale other one is not read (and a refresh of all reads them all)
        with tempfile.TemporaryDirectory() as ot_:
            keep_ot_ = {k: globals()[k] for k in ("HIST", "PCACHE", "_SIG", "read_claude", "read_codex", "codex_homes_gone", "fetch_grok", "fetch_muse", "fetch_kimi", "read_gemini_any", "refresh_live", "probe_claude")}
            read_ = []
            try:
                globals().update(HIST=os.path.join(ot_, "h.jsonl"), PCACHE=os.path.join(ot_, "p.json"), _SIG=None, read_claude=lambda: {}, codex_homes_gone=lambda: False, read_codex=lambda *a_, **k_: ({}, {}),
                                 fetch_grok=lambda now_: (read_.append("grok"), ({"ts": int(now_), "w": 0.1}, None))[1], fetch_muse=lambda now_: (read_.append("muse"), (None, None))[1],
                                 fetch_kimi=lambda now_: (read_.append("kimi"), (None, None))[1], read_gemini_any=lambda now_: (read_.append("gemini"), (None, "x"))[1],
                                 refresh_live=lambda pid, now_: None, probe_claude=lambda: 0)
                ost_ = Store.__new__(Store)
                ost_.lock, ost_.refreshing, ost_.hist = threading.RLock(), threading.Lock(), []
                ost_.rebuild, ost_.read_rollouts, ost_.append_rollouts, ost_.mark_import = (lambda now_: {"providers": []}), (lambda *a_, **k_: []), (lambda new_: None), (lambda now_: None)
                assert ost_.refresh(["grok"]) is not None and read_ == ["grok"], read_         # muse, kimi and gemini are stale (never read) and were left alone
                read_.clear()
                assert ost_.refresh(list(PROVIDERS)) is not None and sorted(read_) == ["gemini", "kimi", "muse"], read_      # every provider: the stale ones are read now (grok, read a moment ago, is fresh)
                # A scheduled sample waiting for Muse never owns either lock or blocks an interactive refresh. A refresh
                # that lands first keeps its whole reading. The slow sample still saves its other providers and the new local state.
                save_pcache({})
                started_, resume_, finished_ = threading.Event(), threading.Event(), []
                def slow_muse_(now_):
                    if not started_.is_set():
                        started_.set()
                        if not resume_.wait(10):
                            raise TimeoutError("test failed to release Muse")
                        return {"ts": int(now_), "w": 0.2, "plan": "Old"}, "old@x.example"
                    return {"ts": int(now_), "w": 0.7, "plan": "New"}, "new@x.example"
                globals().update(fetch_muse=slow_muse_, refresh_live=keep_ot_["refresh_live"])
                worker_ = threading.Thread(target=lambda: finished_.append(ost_.take()), daemon=True)
                worker_.start()
                try:
                    assert started_.wait(5) and not ost_.refresh_running()
                    assert ost_.lock.acquire(timeout=1), "a slow Muse read held the Store lock"
                    try:
                        with pcache_txn(wait=1) as cur_:
                            cur_["credits_claims"] = {"test": {"id": "kept"}}
                        globals()["read_claude"] = lambda: {"after": {"ts": 123}}
                    finally:
                        ost_.lock.release()
                    assert ost_.refresh(["muse"]) is not None
                finally:
                    resume_.set()
                    worker_.join(10)
                assert finished_ and not worker_.is_alive()
                final_ = load_pcache()
                assert final_["muse"]["seat"]["w"] == 0.7 and final_["emails"]["muse"] == {"muse": "new@x.example"}
                assert final_["pnote"]["muse"] == "Plan: New" and final_["credits_claims"]["test"]["id"] == "kept"
                assert latest_of(ost_.hist, "muse")["muse"]["muse"]["w"] == 0.7
                assert "muse" not in ost_.hist[-1] and "grok" in ost_.hist[-1] and "after" in ost_.hist[-1]["s"]
                # Reverse completion order. A scheduled result landing during a forced read must not donate its idle flag,
                # plan or address to the forced result, even if that plan and address match the ones before both reads.
                def intervening_(now_):
                    with pcache_txn() as cur_:
                        cur_["muse"] = {"at": int(now_), "seat": {"ts": int(now_), "idle": True}}
                        cur_["pnote"]["muse"] = "Plan: Old"
                        cur_["emails"]["muse"] = {"muse": "old@x.example"}
                    return {"ts": int(now_), "w": 0.8, "plan": "New"}, "new@x.example"
                globals()["fetch_muse"] = intervening_
                refresh_live("muse", int(time.time()) + 1)
                final_ = load_pcache()
                assert final_["muse"]["seat"]["w"] == 0.8 and "idle" not in final_["muse"]["seat"]
                assert final_["pnote"]["muse"] == "Plan: New" and final_["emails"]["muse"] == {"muse": "new@x.example"}
            finally:
                globals().update(keep_ot_)
        # refresh_live() reads one live provider, forced, into the provider cache; a sample right after reads nothing again
        with tempfile.TemporaryDirectory() as rl_:
            keep_pc_, keep_f_ = PCACHE, {k: globals()[k] for k in ("fetch_grok", "read_gemini_any")}
            globals()["PCACHE"] = os.path.join(rl_, "p.json")
            seen_ = []
            try:
                globals().update(fetch_grok=lambda now_: (seen_.append(now_), ({"ts": int(now_), "w": 0.1}, "g@x.example"))[1],
                                 read_gemini_any=lambda now_: (seen_.append("g"), ({"ts": int(now_), "email": "a@x.example", "n": {"w1": "W"}, "w1": 0.2}, ""))[1])
                refresh_live("grok", 1000)
                refresh_live("gemini", 1000)
                c_ = load_pcache()
                assert c_["grok"]["at"] == 1000 and c_["emails"]["grok"] == {"grok": "g@x.example"} and c_["gemini_read"]["at"] == 1000 and c_["emails"]["gemini"] == {"antigravity": "a@x.example"}
                rec_, cache_ = {}, load_pcache()
                run_live(["grok", "gemini"], rec_, cache_, 1100, False)
                assert seen_ == [1000, "g"] and rec_["grok"]["grok"]["w"] == 0.1 and rec_["gemini"]["antigravity"]["w1"] == 0.2 and "email" not in rec_["gemini"]["antigravity"], (seen_, rec_)       # fresh: not read again
                assert cache_["gemini_read"]["seat"]["email"] == "a@x.example"                                  # the cached read keeps the address; only the recorded copy lost it
                run_live(["grok", "gemini"], rec_, cache_, 1000 + GEMINI_EVERY + 1, False)
                assert seen_[2:] == ["g"], seen_                                                                # Gemini's own window is shorter than Grok's
                run_live(["grok"], rec_, cache_, 1100, True)
                assert seen_[-1] == 1100                                                                         # forced
                globals().update(fetch_grok=lambda now_: 1 / 0)
                rec_ = {}
                run_live(["grok"], rec_, cache_, 99999, True)
                assert rec_["grok"]["grok"] == {"ok": False, "note": "Grok usage unavailable (ZeroDivisionError)"}
            finally:
                globals().update(keep_f_, PCACHE=keep_pc_)
        # A4: self-update. What to do about drift is one pure decision
        D_ = ["usage-history.py"]
        assert update_decision([], True, False, None, 100) == "none" and update_decision(D_, False, False, None, 100) == "manual" and update_decision(D_, True, True, None, 100) == "wait"
        assert update_decision(D_, True, False, None, 100) == "apply" and update_decision(D_, True, False, {"ok": True, "sig": "usage-history.py", "at": 99}, 100) == "apply"
        assert update_decision(D_, True, False, {"ok": False, "sig": "usage-history.py", "at": 100}, 100 + UPDATE_RETRY - 1) == "backoff"       # the same files failed a moment ago
        assert update_decision(D_, True, False, {"ok": False, "sig": "usage-history.py", "at": 100}, 100 + UPDATE_RETRY) == "apply"             # ... and again after the wait
        assert update_decision(D_ + ["x"], True, False, {"ok": False, "sig": "usage-history.py", "at": 100}, 101) == "apply"                      # other files: tried at once
        assert update_decision(["b", "a"], True, False, {"ok": False, "sig": "a|b", "at": 100}, 101) == "backoff"                                 # order does not matter
        RF_ = {"ok": False, "restartFailed": True, "sig": "usage-history.py", "sha": "abc1234def", "at": 100}                                     # installed, but the new code would not start
        assert update_decision(D_, True, False, None, 100 + 10 * UPDATE_RETRY, "abc1234def", None, hold=RF_) == "hold"                                            # the same commit: never again by itself, however long ago
        assert update_decision(D_, True, False, None, 101, "fff9999aaa", None, hold=RF_) == "apply"                                                               # a newer commit: applied as usual
        assert update_decision(D_, True, False, None, 101, "", None, hold=dict(RF_, sha="")) == "hold" and update_decision(D_ + ["x"], True, False, None, 101, "", None, hold=dict(RF_, sha="")) == "apply"       # no commit known: the files decide
        assert update_decision(D_, False, False, None, 101, "abc1234def", None, hold=RF_) == "manual" and update_decision([], True, False, None, 101, "abc1234def", None, hold=RF_) == "none"      # Update now is never held back
        assert ref_sha({"ref": "origin/main abc1234def5678"}) == "abc1234def56" and ref_sha({}) == "" and ref_sha(None) == ""
        # the hold is keyed on the server files' content: the git blob ids of usage-history.py and dashboard_settings.py at the commit
        B1_, B2_ = {"usage-history.py": "b1", "dashboard_settings.py": None}, {"usage-history.py": "b2", "dashboard_settings.py": None}
        RB_ = dict(RF_, serverBlobs=B1_)
        assert update_decision(D_, True, False, None, 101, "fff9999aaa", B1_, hold=RB_) == "hold"                   # an unrelated new commit with the same server files: the same code, held
        assert update_decision(D_, True, False, None, 101, "abc1234def", B2_, hold=RB_) == "apply"                  # a commit that changes a server file: new code, installed (even under the commit it was held for)
        assert update_decision(D_, True, False, None, 101, "fff9999aaa", {"usage-history.py": "b1", "dashboard_settings.py": "b3"}, hold=RB_) == "apply"      # a server file that came or changed
        assert update_decision(D_, True, False, None, 101, "abc1234def", None, hold=RB_) == "hold" and update_decision(D_, True, False, None, 101, "fff9999aaa", None, hold=RB_) == "apply"      # a drift state without blobs (an older rotator-sync): the commit decides, as before
        assert update_decision(D_, True, False, None, 101, "abc1234def", B1_, hold=RF_) == "hold" and update_decision(D_, True, False, None, 101, "fff9999aaa", B1_, hold=RF_) == "apply"      # an old record (no blobs): the commit decides, as before
        assert update_decision(D_, True, False, None, 101, "", B1_, hold=dict(RB_, sha="")) == "hold" and update_decision(D_, True, False, None, 101, "", B1_, hold=dict(RF_, sha="")) == "hold" and update_decision(D_ + ["x"], True, False, None, 101, "", B1_, hold=dict(RF_, sha="")) == "apply"      # neither: the same files
        assert drift_blobs({"serverBlobs": {"a": "x", "b": None}}) == {"a": "x", "b": None} and drift_blobs({"serverBlobs": {"a": None, "b": None}}) is None and drift_blobs({}) is None and drift_blobs({"serverBlobs": {}}) is None and drift_blobs({"serverBlobs": "x"}) is None and drift_blobs(None) is None
        NB_ = drift_blobs({"serverBlobs": {"usage-history.py": None, "dashboard_settings.py": None}})      # a git failure at record time wrote nothing but nulls: unknown, so the commit decides
        assert NB_ is None and update_decision(D_, True, False, None, 101, "abc1234def", NB_, hold=RB_) == "hold" and update_decision(D_, True, False, None, 101, "fff9999aaa", NB_, hold=RB_) == "apply"
        # what the page says about the way back: the crash text, with the sign-in warning; the slow-start text has no roll-back advice and no hold
        TAIL_ = "Until you go back, the dashboard will not start at your next sign-in. See .usage-app-log.txt. To go back, "
        assert changed_server_files() == [] and "usage-history.py" in read_server_sigs() and b"".join(read_server_sigs().values()) == read_server_sig() == SERVER_SIG      # this process runs the files on disk
        with tempfile.TemporaryDirectory() as bk_:      # the way back names the backup that holds the code this process loaded: found by its bytes in the live folder (HERE), not by its name or date
            here_keep_, sigs_keep_ = HERE, SERVER_SIGS
            try:
                globals().update(HERE=bk_, SERVER_SIGS={"usage-history.py": b"running O", "dashboard_settings.py": b"settings O"})
                nomatch_ = lambda f: "no saved copy matches the running %s; restore the copy of %s this dashboard is running (for example from your rotator clone: git show <the commit you were running>:windows/%s)" % (f, f, f)
                NOMATCH_ = nomatch_("usage-history.py")
                PAGES_ = " If the update also replaced the page files (usage-dashboard.template.html, settings.js, usage-sim.js), restore each from its newest .bak-sync copy (after two failed updates in a row, the one before it)."      # always appended: whether the pull replaced page files is not known
                assert restart_failed_text("w", changed=["usage-history.py"]).endswith(TAIL_ + NOMATCH_ + "." + PAGES_)      # no backup at all
                open(os.path.join(bk_, "usage-history.py.bak-sync-20260101-000000"), "wb").write(b"running O")        # S1: what a pull of X saved (O, the running code)
                open(os.path.join(bk_, "usage-history.py.bak-sync-20260102-000000"), "wb").write(b"crashing X")       # S2: what the next pull (of Y) saved over the disk: X, which crashes too
                open(os.path.join(bk_, "usage-history.py.bak-sync-20260103-000000"), "wb").write(b"running OO")       # the same size as nothing else; and not the running code
                assert restart_failed_text("w", changed=["usage-history.py"]).endswith(TAIL_ + "restore usage-history.py from usage-history.py.bak-sync-20260101-000000." + PAGES_)      # two crashing updates in a row: the copy of O, not X's and not the newest
                open(os.path.join(bk_, "usage-history.py.bak-sync-20260104-000000"), "wb").write(b"running O")        # a later copy of the same bytes: the newest that matches
                assert server_backup_for_running("usage-history.py") == "usage-history.py.bak-sync-20260104-000000" and server_backup_for_running("dashboard_settings.py") is None
                os.remove(os.path.join(bk_, "usage-history.py.bak-sync-20260104-000000"))
                open(os.path.join(bk_, "dashboard_settings.py.bak-sync-20260101-000000"), "wb").write(b"settings O")
                rf_both_ = restart_failed_text("w", changed=["usage-history.py", "dashboard_settings.py"])
                assert rf_both_.endswith(TAIL_ + "restore usage-history.py from usage-history.py.bak-sync-20260101-000000 and dashboard_settings.py from dashboard_settings.py.bak-sync-20260101-000000." + PAGES_)
                os.remove(os.path.join(bk_, "dashboard_settings.py.bak-sync-20260101-000000"))
                assert restart_failed_text("w", changed=["usage-history.py", "dashboard_settings.py"]).endswith(TAIL_ + "restore usage-history.py from usage-history.py.bak-sync-20260101-000000; " + nomatch_("dashboard_settings.py") + "." + PAGES_)      # one file with a copy, one without
                NODIFF_ = "Installed, but the new dashboard code did not start: w. The old one is still running, and automatic updates will skip this version. See .usage-app-log.txt. Nothing needs restoring: the server files on disk already match the running code." + PAGES_
                assert restart_failed_text("w", changed=[]) == NODIFF_ and "To go back" not in NODIFF_ and "usage-history.py" not in NODIFF_.replace(PAGES_, "")      # nothing differs on disk (not expected after a crash): said so, the server files are not listed
                globals()["SERVER_SIGS"] = dict(SERVER_SIGS, **{"dashboard_settings.py": b"older"})
                globals()["read_server_sigs"], rss_keep_ = (lambda: {"usage-history.py": b"running O", "dashboard_settings.py": b"newer"}), read_server_sigs
                try:
                    assert changed_server_files() == ["dashboard_settings.py"] and restart_failed_text("w").endswith("To go back, " + nomatch_("dashboard_settings.py") + "." + PAGES_)      # only the file whose content differs from what was loaded
                finally:
                    globals()["read_server_sigs"] = rss_keep_
            finally:
                globals().update(HERE=here_keep_, SERVER_SIGS=sigs_keep_)
        assert restart_slow_text() == "Installed, but the new dashboard did not become ready in %d s (new code, or a slow start on a busy PC); the old one is still running. See .usage-app-log.txt; Update now tries the restart again." % RESTART_READY_WAIT
        # a backup's name is not a token: the long names of the server files stay readable in what the owner is told to restore
        BK_ = "usage-history.py.bak-sync-20260102-030405", "dashboard_settings.py.bak-sync-20260102-030405"
        assert all(len(x_) >= 40 for x_ in BK_) and scrub_update("restore " + BK_[0] + ", " + BK_[1]) == "restore " + BK_[0] + ", " + BK_[1]
        assert scrub_update("x " + "A" * 45 + " y") == "x [redacted] y" and scrub_update("C:/a/" + BK_[1]) == "C:/a/" + BK_[1] and "[redacted]" in scrub_update("k" * 70 + ".bak-sync-20260102-030405")      # a real token is still redacted; so is one that only ends like a backup's name
        rec_b_ = "rotator-sync: recovered an interrupted update: 1 file(s) put back; restore by hand: C:\\Dev\\rot\\usage-history.py (from %s), C:\\Dev\\rot\\dashboard_settings.py (from %s), n.py (added by the update: delete it)" % BK_
        assert update_outcome(1, rec_b_)[1] == "The update failed and some files could not be put back: C:\\Dev\\rot\\usage-history.py (from %s), C:\\Dev\\rot\\dashboard_settings.py (from %s), n.py (added by the update: delete it)" % BK_, update_outcome(1, rec_b_)[1]
        assert scrub_update(rf_both_) == rf_both_ and "dashboard_settings.py from dashboard_settings.py.bak-sync-20260101-000000" in rf_both_      # the text that names the backups survives the scrub the other texts go through
        assert update_notes(rec_b_) == [rec_b_] and update_outcome(0, "replaced a.py\n" + rec_b_)[1] == "Updated 1 file. " + rec_b_
        assert update_outcome(1, "rotator-sync: the update failed (OSError: x); these could not be put back, restore by hand: usage-history.py (from %s), a.py (added by the update: delete it)\n" % BK_[0])[1] == "The update failed and some files could not be put back: usage-history.py (from %s), a.py (added by the update: delete it)" % BK_[0]
        with tempfile.TemporaryDirectory() as ut_:
            cfg_ = os.path.join(ut_, "rotator.local.json")
            assert autoupdate_enabled(cfg_) is True                                                       # no file: on
            for txt_, want_ in (('{"autoUpdate": false}', False), ('{"autoUpdate": true}', True), ('{}', True), ('not json', True), ('{"autoUpdate": 0}', True)):
                open(cfg_, "w").write(txt_)
                assert autoupdate_enabled(cfg_) is want_, txt_
            ok_, txt_, rs_ = update_outcome(0, "replaced usage-history.py\nadded    new.py\nrotator-sync: the usage dashboard's files changed")
            assert ok_ and txt_ == "Updated 2 files." and rs_ is True
            ok_, txt_, rs_ = update_outcome(0, "replaced usage-dashboard.template.html\nrotator-sync: the usage dashboard's page is updated")
            assert ok_ and txt_ == "Updated 1 file." and rs_ is False
            ok_, txt_, rs_ = update_outcome(0, "replaced dashboard_settings.py\nrotator-sync: the usage dashboard's files changed")        # imported once at start: the server restarts for it too
            assert ok_ and txt_ == "Updated 1 file." and rs_ is True
            ok_, txt_, rs_ = update_outcome(0, "replaced rotator_access.py\nrotator-sync: the rotate proxy's files changed; stop the running proxy (Task Scheduler task \"P\") and it is relaunched\n")
            assert ok_ and txt_ == "Updated 1 file. rotator-sync: the rotate proxy's files changed; stop the running proxy (Task Scheduler task \"P\") and it is relaunched" and rs_ is False, txt_
            assert update_outcome(0, "replaced usage-sim.js\nrotator-sync: the usage dashboard's page is updated (reload)")[1] == "Updated 1 file."      # the plain status is not repeated
            assert update_outcome(0, "replaced x.py\nrotator-sync: the rotate proxy's files changed; see a@b.example\n")[1] == "Updated 1 file. rotator-sync: the rotate proxy's files changed; see [email]"
            assert update_notes("rotator-sync: fetch failed, using the clone as it is: x\nrotator-sync: recovered an interrupted update: 1 file(s) put back\nrotator-sync: warning: could not delete the update journal\n") == []      # not for the owner to act on
            rec_ = "rotator-sync: recovered an interrupted update: 1 file(s) put back; restore by hand: a.py, b.ps1"
            assert update_notes("x\n" + rec_ + "\n") == [rec_]      # it asks the owner to act
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "rotator-sync.py"), encoding="utf-8") as fh_:
                rs_src_ = fh_.read()
            assert all(p_ in rs_src_ for p_ in UPDATE_NOTES + (RECOVERED_NOTE, "restore by hand")), [p_ for p_ in UPDATE_NOTES + (RECOVERED_NOTE, "restore by hand") if p_ not in rs_src_]      # rotator-sync's wording changed: the page would silently stop showing the line
            assert update_notes("rotator-sync: fetch failed, using the clone as it is: x\nrotator-sync: the dashboard installer changed; re-run it\nrotator-sync: the rotate proxy's files changed; stop it\n") == ["rotator-sync: the dashboard installer changed; re-run it", "rotator-sync: the rotate proxy's files changed; stop it"]
            assert update_outcome(0, "replaced dashboard_settings.py\nrotator-sync: the dashboard installer changed; re-run it\n")[1].endswith("re-run it")
            assert update_outcome(0, "rotator-sync: nothing to pull, live already matches the ref") == (True, "Already up to date.", False)
            assert update_outcome(0, "rotator-sync: recovered an interrupted update: 1 file(s) put back; restore by hand: x.py\n") == (True, "Already up to date. rotator-sync: recovered an interrupted update: 1 file(s) put back; restore by hand: x.py", False)
            assert update_outcome(0, "rotator-sync: recovered an interrupted update: 1 file(s) put back\n") == (True, "Already up to date.", False)      # a recovery that put everything back asks for nothing
            ok_, txt_, rs_ = update_outcome(1, "rotator-sync: another update is running; nothing was changed\n")
            post_ = update_outcome(1, "replaced usage-history.py\nPermissionError")
            assert not post_[0] and post_[2] and "installed" in post_[1]
            assert not ok_ and "another update is running" in txt_ and "Nothing was changed" in txt_ and rs_ is False and not update_outcome(2, "")[0]
            # a failed pull whose rollback could not put files back: not "Nothing was changed", the whole list (not cut at 200), scrubbed
            many_ = ", ".join("windows/file%02d.py" % i for i in range(30))
            ok_, txt_, rs_ = update_outcome(1, "replaced a.py\nrotator-sync: the update failed (PermissionError: [WinError 5] Access is denied: 'C:\\\\Users\\\\x\\\\a-very-long-path\\\\usage-history.py.tmp-sync' -> 'C:\\\\Users\\\\x\\\\a-very-long-path\\\\usage-history.py'); these could not be put back, restore them from their .bak-sync-20261209T1200 copies: %s\n" % many_)
            assert ok_ is False and rs_ is False and txt_ == "The update failed and some files could not be put back; restore them from their .bak-sync-20261209T1200 copies: " + many_ and "Nothing was changed" not in txt_ and len(many_) > 200, txt_
            ok_, txt_, _ = update_outcome(1, "rotator-sync: the update failed (OSError: x); these could not be put back, restore them from their .bak-sync-1 copies: a.py, b@example.com, sk-ant-abcdefghij\n")
            assert txt_ == "The update failed and some files could not be put back; restore them from their .bak-sync-1 copies: a.py, [email], [redacted]", txt_
            assert update_outcome(1, "x\nrotator-sync: the update failed (OSError: tok sk-ant-abcdefghijklmnop); every file was put back as it was\n")[1] == "The update did not install (rotator-sync: the update failed (OSError: tok [redacted]); every file was put back as it was). Nothing was changed."      # every branch is scrubbed
            assert update_outcome(1, "rotator-sync: recovered an interrupted update: 1 file(s) put back; restore by hand: x.py\n")[1] == "The update failed and some files could not be put back: x.py"
            rec_s_ = "rotator-sync: recovered an interrupted update: 0 file(s) put back; restore by hand: a.py (from a.py.bak-sync-S1), b.py (added by the update: delete it)\n"      # the list carries each file's own backup: the stamp is not stated a second time
            assert update_outcome(1, rec_s_)[1] == "The update failed and some files could not be put back: a.py (from a.py.bak-sync-S1), b.py (added by the update: delete it)" and update_outcome(1, rec_s_)[1].count("bak-sync") == 1
            # the restart command: same interpreter, script by full path, the arguments as they were, no doubled --wait-port
            nsa_ = new_server_argv(["usage-history.py", "--serve", "--port", "8787", "--state-dir", "D:/s", "--wait-port", "5"], "pw.exe", 40)
            assert nsa_ == ["pw.exe", os.path.abspath("usage-history.py"), "--serve", "--port", "8787", "--state-dir", "D:/s", "--wait-port", "40"], nsa_
            nsb_ = new_server_argv(["usage-history.py", "--serve", "--ready-file", "old", "--port", "8787", "--wait-port", "5"], "pw.exe", 40, "D:/s/r")     # an old ready file is replaced, never doubled
            assert nsb_ == ["pw.exe", os.path.abspath("usage-history.py"), "--serve", "--port", "8787", "--wait-port", "40", "--ready-file", "D:/s/r"], nsb_
            # waiting for the new server: it ends first (keep the old one), writes its file (go ahead) or does neither in time (timeout); a fake clock, no real process
            clk_ = [0.0]
            wr_ = lambda poll, ready: wait_ready(poll, ready, 90, clock=lambda: clk_[0], sleep=lambda s: clk_.__setitem__(0, clk_[0] + s))
            assert wr_(lambda: None, lambda: clk_[0] >= 30) == "ready" and 30 <= clk_[0] < 31
            clk_[0] = 0.0
            assert wr_(lambda: 1 if clk_[0] >= 10 else None, lambda: False) == "exited" and clk_[0] < 11
            clk_[0] = 0.0
            assert wr_(lambda: None, lambda: False) == "timeout" and 90 <= clk_[0] < 91
            clk_[0] = 0.0
            assert wr_(lambda: 0, lambda: True) == "exited"                                                   # a child that wrote its file and is already gone is not trusted
            rf_ = os.path.join(ut_, "ready-file")
            write_ready(rf_)
            assert open(rf_).read() == str(os.getpid()) and not os.path.exists(rf_ + ".tmp")
            # the build id: server code + the page files; it changes with either
            open(os.path.join(ut_, "usage-dashboard.template.html"), "w").write("a")
            open(os.path.join(ut_, "usage-sim.js"), "w").write("b")
            id1_ = build_id(ut_)
            assert re.fullmatch(r"[0-9a-f]{10}", id1_) and build_id(ut_) == id1_
            open(os.path.join(ut_, "usage-sim.js"), "w").write("c")
            assert build_id(ut_) != id1_ and build_id(os.path.join(ut_, "none")) not in (id1_, build_id(ut_))
            id2_ = build_id(ut_)
            open(os.path.join(ut_, "settings.js"), "w").write("s1")
            id3_ = build_id(ut_)
            assert id3_ != id2_
            open(os.path.join(ut_, "settings.js"), "w").write("s2")
            assert build_id(ut_) != id3_                                                                  # the Settings panel's script is part of the page
            # serverBuild: the server's code only. It is in the /api/data payload, stays put when a page file changes and moves when the server code does
            sb1_ = server_build_id()
            assert re.fullmatch(r"[0-9a-f]{10}", sb1_) and server_build_id() == sb1_ and build([], 5, {}, False, {"build": "abc", "serverBuild": sb1_, "update": {}})["serverBuild"] == sb1_ and "serverBuild" not in build([], 5, {}, False, {"build": "abc"})
            open(os.path.join(ut_, "settings.js"), "w").write("s3")
            open(os.path.join(ut_, "usage-sim.js"), "w").write("c2")
            assert server_build_id() == sb1_ and build_id(ut_) != id3_                                    # page files changed: build moved, serverBuild did not
            sig_was_ = SERVER_SIG
            try:
                globals()["SERVER_SIG"] = sig_was_ + b"newer"
                assert server_build_id() != sb1_ and build_id(ut_) != id3_                                # the server's code changed: serverBuild moved
            finally:
                globals()["SERVER_SIG"] = sig_was_
            assert server_build_id() == sb1_ and load_extra()["serverBuild"] == sb1_ and build([], 5, {}, True, load_extra())["serverBuild"] == sb1_      # what /api/data serves
            # serverStale: the server's files on disk differ from what this process loaded: the page must not reload onto new page code while the old server answers
            assert server_stale() is False and build([], 5, {}, True, load_extra())["serverStale"] is False
            keep_rs_ = read_server_sig
            try:
                globals()["read_server_sig"] = lambda: SERVER_SIG + b"newer"
                assert server_stale() is True and build([], 5, {}, True, load_extra())["serverStale"] is True
                def boom_(): raise RuntimeError("x")
                globals()["read_server_sig"] = boom_
                assert server_stale() is False                                                            # an unreadable file is not a stale server
            finally:
                globals()["read_server_sig"] = keep_rs_
            assert server_stale() is False
            # an update installing, a restart on its way or one that failed: the page files may be new while the server code is not, so the server counts as stale whatever is on disk
            try:
                for kw_, want_ in ((dict(state="running"), True), (dict(state="restart_failed"), True), (dict(state="idle", restart=True), True), (dict(state="failed", restart=False), False), (dict(state="idle", restart=False), False)):
                    UPDATE.update(dict({"state": "idle", "restart": False}, **kw_))
                    assert server_stale() is want_ and load_extra()["serverStale"] is want_, (kw_, want_)
                order_, bid_, ss_ = [], build_id, server_stale
                globals().update(build_id=lambda here=None: (order_.append("build"), bid_(here))[1], server_stale=lambda: (order_.append("stale"), ss_())[1])
                try:
                    load_extra()
                finally:
                    globals().update(build_id=bid_, server_stale=ss_)
                assert order_ == ["build", "stale"], order_                      # one snapshot: the page files are read first, the server files after, so a swap between the two reads can only make the page wait
            finally:
                UPDATE.update(state="idle", text="", restart=False)
            assert SERVER_SIG.startswith(b'"""usage-history') and build([], 5, {}, False, {"build": "abc", "update": {"auto": True}})["build"] == "abc" and "build" not in build([], 5, {}, False, {})
            # a git checkout (a clone, or a worktree of one) is never updated by the dashboard: that is git's job, and rotator-sync would replace its working files
            gd_ = os.path.join(ut_, "co", "windows")
            os.makedirs(gd_)
            assert not in_checkout(gd_)
            open(os.path.join(ut_, "co", ".git"), "w").write("gitdir: x")             # a worktree's .git is a file
            assert in_checkout(gd_) and in_checkout(os.path.join(ut_, "co"))
            assert not in_checkout(ut_) and in_checkout(os.path.join(os.path.dirname(HERE), "windows")) == any(os.path.exists(os.path.join(d, ".git")) for d in (HERE, os.path.dirname(HERE)))
            # Store.update: rotator-sync --pull (injected here), then a restart only when a server file was replaced
            sd_ = os.path.join(ut_, "state")
            os.makedirs(sd_)
            keep_u_ = {k: globals()[k] for k in ("STATE", "PCACHE", "HERE", "read_server_sig", "read_server_sigs")}
            globals().update(STATE=sd_, PCACHE=os.path.join(sd_, "p.json"), HERE=ut_, read_server_sig=lambda: SERVER_SIG, read_server_sigs=lambda: SERVER_SIGS)      # the files on disk are the ones this process loaded, unless a test says otherwise
            open(os.path.join(ut_, "rotator-sync.py"), "w").write("")
            open(os.path.join(sd_, ".rotator-drift.json"), "w").write(json.dumps({"differing": ["usage-history.py"], "ref": "origin/main abc1234def", "serverBlobs": {"usage-history.py": "b1", "dashboard_settings.py": None}}))
            try:
                us = Store.__new__(Store)
                us.lock, us.refreshing, ub_ = threading.RLock(), threading.Lock(), []
                us.rebuild = lambda now: ub_.append("rebuild")
                us.blob = {"update": {"auto": True, "checkout": False, "state": "failed", "text": "an older failure", "attempt": 5, "done": None}, "serverStale": False, "build": "b"}      # what the last rebuild served
                seen_ = []
                runs_ = []

                def fake_run(rc, out):
                    def f(argv, timeout, **kw):
                        runs_.append((argv, timeout))
                        return subprocess.CompletedProcess(argv, rc, out, "")
                    return f
                us.restart = lambda: (ub_.append("restart"), True)[1]
                def seeing_run_(rc, out):          # what /api/data would serve while the pull is running
                    def f(argv, timeout, **kw):
                        runs_.append((argv, timeout))
                        seen_.append(dict(us.blob["update"], stale=us.blob["serverStale"]))
                        return subprocess.CompletedProcess(argv, rc, out, "")
                    return f
                res_ = us.update(run=seeing_run_(0, "replaced usage-history.py\n"), delay=0)
                assert seen_[0]["state"] == "running" and seen_[0]["text"] == "" and seen_[0]["attempt"] > 5 and seen_[0]["stale"] is True, seen_      # the served blob says "running" at once, not what the last rebuild saw, and the server counts as stale meanwhile
                assert res_.pop("attempt") == UPDATE["attempt"] == us.blob["update"]["attempt"] == seen_[0]["attempt"] and us.blob["update"]["state"] == "idle"      # the answer carries the id the page waits for; the blob follows the outcome with no rebuild
                assert res_ == {"outcome": "ok", "text": "Updated 1 file.", "restart": True} and runs_[0][0][-3:-1] == ["--pull", "--state"] and runs_[0][0][-1] == os.path.join(sd_, ".rotator-drift.json")
                end_ = time.time() + 5
                while "restart" not in ub_ and time.time() < end_:
                    time.sleep(0.02)
                assert ub_ == ["restart"] and us.refreshing.locked() and UPDATE["state"] == "idle"          # the lock is kept: the process is about to be replaced
                assert seen_[0]["restart"] is False and us.blob["update"]["restart"] is True and UPDATE["restart"] is True and us.update_info()["restart"] is True      # served at once: another page sees the restart on its way, and offers no Update now
                c_ = load_pcache()
                assert c_["updated"]["sha"] == "abc1234def" and c_["updated"]["restart"] is True and c_["update_try"]["ok"] is True and c_["update_try"]["sig"] == "usage-history.py"
                # a restart that cannot happen: the old server carries on, says so, and gives the lock back
                us.refreshing.release()
                us.restart = lambda: False
                ub_.clear()
                us.update(run=fake_run(0, "replaced usage-history.py\n"), delay=0)
                end_ = time.time() + 5
                while us.refreshing.locked() and time.time() < end_:
                    time.sleep(0.02)
                assert not us.refreshing.locked() and UPDATE["state"] == "restart_failed" and "could not restart" in UPDATE["text"]
                assert us.blob["update"]["state"] == "restart_failed" and us.blob["update"]["text"] == UPDATE["text"] and us.blob["serverStale"] is True and ub_ == []      # served at once, without a sampler rebuild
                assert us.blob["update"]["restart"] is False and us.update_info()["restart"] is False      # the failed restart is no longer on its way: the failure text is what is shown
                assert UPDATE["text"] == "Installed, but the dashboard could not restart itself: it gave no reason. Re-run usage-app-install.ps1 (it stops the running dashboard and starts it again)." and "did not install" not in UPDATE["text"]      # installed: not "the last update did not install"
                us.restart_why = "the new server was not ready in 90 s"
                us.update(run=fake_run(0, "replaced usage-history.py\n"), delay=0)
                end_ = time.time() + 5
                while us.refreshing.locked() and time.time() < end_:
                    time.sleep(0.02)
                SLOW_ = "Installed, but the new dashboard did not become ready in 90 s (new code, or a slow start on a busy PC); the old one is still running. See .usage-app-log.txt; Update now tries the restart again."
                assert UPDATE["state"] == "restart_failed" and UPDATE["text"] == SLOW_ == restart_slow_text() and "go back" not in UPDATE["text"] and "Re-run" not in UPDATE["text"], UPDATE["text"]      # not ready in time: no roll-back advice ...
                assert load_pcache()["update_try"].get("restartFailed") is None and held_state(read_drift(), load_pcache()) is None and update_decision(["usage-history.py"], True, False, load_pcache()["update_try"], time.time() + 1, "abc1234def", drift_blobs(read_drift())) == "apply"      # ... and no hold
                # the new code crashed and no backup holds the running code: the way back names only the server files whose content on disk is not what this server loaded, each with no saved copy
                us.restart_why = RESTART_EXITED + " (exit 1)"
                globals()["read_server_sigs"] = lambda: dict(SERVER_SIGS, **{"usage-history.py": b"newer"})
                us.update(run=fake_run(0, "replaced usage-history.py\n"), delay=0)
                end_ = time.time() + 5
                while us.refreshing.locked() and time.time() < end_:
                    time.sleep(0.02)
                assert UPDATE["text"] == "Installed, but the new dashboard code did not start: the new server stopped before it was ready (exit 1). The old one is still running, and automatic updates will skip this version. Until you go back, the dashboard will not start at your next sign-in. See .usage-app-log.txt. To go back, no saved copy matches the running usage-history.py; restore the copy of usage-history.py this dashboard is running (for example from your rotator clone: git show <the commit you were running>:windows/usage-history.py). If the update also replaced the page files (usage-dashboard.template.html, settings.js, usage-sim.js), restore each from its newest .bak-sync copy (after two failed updates in a row, the one before it).", UPDATE["text"]
                us.restart_why = RESTART_EXITED + " (exit 1)"      # the new code crashed: no "re-run the installer" (it would stop the working server and start the crashing one)
                BKO_ = "usage-history.py.bak-sync-20260102-030405", "dashboard_settings.py.bak-sync-20260102-030405"      # the pull saved the running code O (what the disk held) under these names
                open(os.path.join(ut_, BKO_[0]), "wb").write(SERVER_SIGS["usage-history.py"])
                pull_ = "replaced usage-history.py\nadded   other.ps1\nrotator-sync: replaced files were backed up as <name>.bak-sync-20260102-030405\n"
                us.update(run=fake_run(0, pull_), delay=0)
                end_ = time.time() + 5
                while us.refreshing.locked() and time.time() < end_:
                    time.sleep(0.02)
                assert UPDATE["state"] == "restart_failed" and UPDATE["text"] == "Installed, but the new dashboard code did not start: the new server stopped before it was ready (exit 1). The old one is still running, and automatic updates will skip this version. Until you go back, the dashboard will not start at your next sign-in. See .usage-app-log.txt. To go back, restore usage-history.py from usage-history.py.bak-sync-20260102-030405. If the update also replaced the page files (usage-dashboard.template.html, settings.js, usage-sim.js), restore each from its newest .bak-sync copy (after two failed updates in a row, the one before it)." and "Re-run" not in UPDATE["text"] and "((" not in UPDATE["text"], UPDATE["text"]
                tried_ = load_pcache()["update_hold"]
                assert load_pcache()["update_try"]["ok"] is True and "restartFailed" not in load_pcache()["update_try"]      # the last attempt is its own record: the hold is not in it
                assert tried_["sha"] == "abc1234def" and tried_["sig"] == "usage-history.py" and tried_["code"] == hashlib.sha1(read_server_sig()).hexdigest()[:10]      # the server files' content (blob ids) of the commit the pull installed is what the hold is keyed on, and what the way back needs; `code`: the held code, which clears it when a server running it is up
                assert tried_["serverBlobs"] == {"usage-history.py": "b1", "dashboard_settings.py": None} and "files" not in tried_ and "stamp" not in tried_, tried_      # the way back is not stored: it is worked out from the files on disk when it is told
                assert update_decision(["usage-history.py"], True, False, load_pcache()["update_try"], time.time() + 10 * UPDATE_RETRY, ref_sha(read_drift()), drift_blobs(read_drift()), tried_) == "hold"      # after the crash-restart the same server files are not installed again, however long after ...
                assert update_decision(["usage-history.py"], True, False, load_pcache()["update_try"], time.time() + 1, "0000000newer", {"usage-history.py": "b2", "dashboard_settings.py": None}, tried_) == "apply"      # ... and a commit that changes a server file is new code
                # two crashing updates in a row over the running code O: the disk holds X (not what runs) and the next pull (of Y) saved X as the newest backup; the advice still names O's copy, the one that holds what is running
                open(os.path.join(ut_, BKO_[1]), "wb").write(SERVER_SIGS["dashboard_settings.py"])
                open(os.path.join(ut_, "usage-history.py.bak-sync-20260102-040405"), "wb").write(b"newer")      # X
                globals()["read_server_sigs"] = lambda: dict(SERVER_SIGS, **{"usage-history.py": b"newer", "dashboard_settings.py": b"newer too"})
                us.update(run=fake_run(0, "replaced usage-history.py\nreplaced dashboard_settings.py\nrotator-sync: replaced files were backed up as <name>.bak-sync-20260102-040405\n"), delay=0)
                end_ = time.time() + 5
                while us.refreshing.locked() and time.time() < end_:
                    time.sleep(0.02)
                assert UPDATE["text"].endswith("To go back, restore usage-history.py from %s and dashboard_settings.py from %s.%s" % (BKO_ + (PAGES_,))), UPDATE["text"]
                # Update now retries the restart and the new code crashes again: this pull replaced nothing, the way back is still the backups that hold the running code
                globals()["read_server_sig"] = lambda: SERVER_SIG + b"newer"
                us.update(run=fake_run(0, "Already up to date.\n"), delay=0)
                end_ = time.time() + 5
                while us.refreshing.locked() and time.time() < end_:
                    time.sleep(0.02)
                assert UPDATE["text"].endswith("To go back, restore usage-history.py from %s and dashboard_settings.py from %s.%s" % (BKO_ + (PAGES_,))), UPDATE["text"]
                tried_ = load_pcache()["update_hold"]
                assert tried_["serverBlobs"] == drift_blobs(read_drift()) and "files" not in tried_, tried_
                globals()["read_server_sigs"] = lambda: SERVER_SIGS
                # a manual Update now whose pull fails keeps the hold, and records the failed attempt next to it
                us.update(run=fake_run(1, "rotator-sync: the update failed (OSError: x); every file was put back as it was\n"), delay=0, now=4242)
                kept_ = load_pcache()["update_hold"]
                assert kept_ == tried_ and not us.refreshing.locked() and load_pcache()["update_try"] == {"at": 4242, "ok": False, "sig": "usage-history.py"}, (kept_, load_pcache())
                assert update_decision(["usage-history.py"], True, False, load_pcache()["update_try"], time.time() + 10 * UPDATE_RETRY, ref_sha(read_drift()), drift_blobs(read_drift()), kept_) == "hold"
                # the hold on blobs X, GitHub moved to Y (a server file changes) and that pull fails: the failure keeps the hold AND its own backoff (no retry at every sample)
                drift_keep_ = open(os.path.join(sd_, ".rotator-drift.json")).read()
                open(os.path.join(sd_, ".rotator-drift.json"), "w").write(json.dumps({"differing": ["usage-history.py"], "ref": "origin/main 0000000newer", "serverBlobs": {"usage-history.py": "b2", "dashboard_settings.py": None}}))
                us.update(run=fake_run(1, "rotator-sync: the update failed (OSError: x); every file was put back as it was\n"), delay=0, now=5000)
                cy_ = load_pcache()
                assert cy_["update_hold"] == tried_ and cy_["update_try"] == {"at": 5000, "ok": False, "sig": "usage-history.py"}, cy_
                assert update_decision(["usage-history.py"], True, False, cy_["update_try"], 5000 + 300, "0000000newer", {"usage-history.py": "b2", "dashboard_settings.py": None}, update_hold_of(cy_)) == "backoff"      # not "apply" every sample
                assert update_decision(["usage-history.py"], True, False, cy_["update_try"], 5000 + UPDATE_RETRY, "0000000newer", {"usage-history.py": "b2", "dashboard_settings.py": None}, update_hold_of(cy_)) == "apply"      # ... and tried again after the wait
                assert update_decision(["usage-history.py"], True, False, cy_["update_try"], 5000 + 300, ref_sha(read_drift()), drift_blobs({"serverBlobs": tried_["serverBlobs"]}), update_hold_of(cy_)) == "hold"      # the held code itself: held first
                open(os.path.join(sd_, ".rotator-drift.json"), "w").write(drift_keep_)
                # a retry of the restart that is only slow (not ready in time) keeps the hold, and so does one whose process cannot be started
                us.restart_why = RESTART_NOT_READY + " 90 s"
                us.update(run=fake_run(0, "Already up to date.\n"), delay=0, now=6000)
                end_ = time.time() + 5
                while us.refreshing.locked() and time.time() < end_:
                    time.sleep(0.02)
                assert UPDATE["text"] == restart_slow_text() and load_pcache()["update_hold"] == tried_ and load_pcache()["update_try"]["ok"] is True, load_pcache()
                us.restart_why = ""
                us.update(run=fake_run(0, "Already up to date.\n"), delay=0, now=6001)
                end_ = time.time() + 5
                while us.refreshing.locked() and time.time() < end_:
                    time.sleep(0.02)
                assert load_pcache()["update_hold"] == tried_      # "installed, but could not restart" is not a verdict on the code either
                us.restart_why = RESTART_EXITED + " (exit 1)"
                # an update that installs different server files (blobs) than the held ones clears the hold; one that installs the held ones does not
                us.update(run=fake_run(0, "Already up to date.\n"), delay=0, now=6002)
                end_ = time.time() + 5
                while us.refreshing.locked() and time.time() < end_:
                    time.sleep(0.02)
                assert load_pcache()["update_hold"]["serverBlobs"] == tried_["serverBlobs"], load_pcache()      # the retried crash refreshed the hold, same blobs
                # the server that runs the held code and is up clears it; one that runs other code (the old server) does not
                assert tried_["code"] != server_build_id() and clear_update_hold() is False and "update_hold" in load_pcache()
                c_ = load_pcache()
                c_["update_hold"]["code"] = server_build_id()
                save_pcache(c_)
                assert clear_update_hold() is True and "update_hold" not in load_pcache() and clear_update_hold() is False
                c_["update_hold"]["code"] = hashlib.sha1(read_server_sig()).hexdigest()[:10]      # put back for the checks below
                save_pcache(c_)
                tried_ = load_pcache()["update_hold"]
                # a hold an older build kept inside update_try (restartFailed) is read as a hold, and the next write moves it
                c_ = load_pcache()
                legacy_ = {k: tried_[k] for k in ("at", "sig", "sha", "serverBlobs")}
                c_.pop("update_hold")
                c_["update_try"] = dict(legacy_, files=["usage-history.py", "dashboard_settings.py"], stamp=".bak-sync-20260102-030405", ok=False, restartFailed=True)
                save_pcache(c_)
                assert update_hold_of(load_pcache()) == legacy_ and held_state(read_drift(), load_pcache()) == {"at": tried_["at"]}
                # the migrated hold has a `code` when the files it replaced are exactly the ones that differ on disk from what this server loaded (the code on disk is then the held code); otherwise it has none
                rs_keep_ = read_server_sigs
                globals()["read_server_sigs"] = lambda: dict(SERVER_SIGS, **{"usage-history.py": b"newer", "dashboard_settings.py": b"newer too"})
                try:
                    mig_ = {"update_try": dict(c_["update_try"])}
                    assert migrate_hold(mig_) == dict(legacy_, code=hashlib.sha1(read_server_sig()).hexdigest()[:10]) and mig_["update_hold"] == dict(legacy_, code=hashlib.sha1(read_server_sig()).hexdigest()[:10]) and mig_["update_try"] == {"at": legacy_["at"], "ok": False, "sig": legacy_["sig"]}, mig_
                    mig_ = {"update_try": dict(c_["update_try"], files=["usage-history.py"])}      # only one of the two changed files was in the held update: the disk is not known to hold the held code
                    assert "code" not in migrate_hold(mig_) and "code" not in mig_["update_hold"], mig_
                    mig_ = {"update_try": {k: v for k, v in c_["update_try"].items() if k != "files"}}      # an older record with no files
                    assert "code" not in migrate_hold(mig_), mig_
                finally:
                    globals()["read_server_sigs"] = rs_keep_
                assert "code" not in migrate_hold({"update_try": dict(c_["update_try"])})      # the disk is what this server loaded: nothing to say about the held code
                us.update(run=fake_run(1, "rotator-sync: the update failed (OSError: x); every file was put back as it was\n"), delay=0, now=7000)
                assert load_pcache()["update_hold"] == legacy_ and load_pcache()["update_try"] == {"at": 7000, "ok": False, "sig": "usage-history.py"}, load_pcache()
                # a pull that installs different server files clears the hold (nothing left to hold back)
                drift_keep_ = open(os.path.join(sd_, ".rotator-drift.json")).read()
                open(os.path.join(sd_, ".rotator-drift.json"), "w").write(json.dumps({"differing": ["usage-history.py"], "ref": "origin/main 0000000newer", "serverBlobs": {"usage-history.py": "b2", "dashboard_settings.py": None}}))
                globals()["read_server_sig"] = lambda: SERVER_SIG      # the files on disk are the ones this server runs: no restart follows
                us.update(run=fake_run(0, "Already up to date.\n"), delay=0, now=8000)
                assert "update_hold" not in load_pcache() and load_pcache()["update_try"]["ok"] is True, load_pcache()
                globals()["read_server_sig"] = lambda: SERVER_SIG + b"newer"
                open(os.path.join(sd_, ".rotator-drift.json"), "w").write(drift_keep_)
                c_ = load_pcache()
                c_["update_hold"] = dict(legacy_)
                save_pcache(c_)
                assert hold_superseded(legacy_, "abc1234def", dict(B1_)) is False and hold_superseded(legacy_, "", {"usage-history.py": "b2", "dashboard_settings.py": None}) is True and hold_superseded(legacy_, "abc1234def", None) is False and hold_superseded(legacy_, "other", None) is True and hold_superseded(None, "x", B1_) is False
                tried_ = load_pcache()["update_hold"]
                # what the page is told: the hold, with its date (the served blob follows the update, and so does Settings)
                held_ = {"at": tried_["at"]}
                us.publish_update()
                assert held_state(read_drift(), load_pcache()) == held_ and us.update_info()["held"] == held_ and us.blob["update"]["held"] == held_, (us.update_info()["held"], us.blob["update"])
                assert held_state(dict(read_drift(), serverBlobs={"usage-history.py": "b2", "dashboard_settings.py": None}), load_pcache()) is None and held_state(dict(read_drift(), differing=[]), load_pcache()) is None      # new server code, or nothing differs: not held
                # the wiring: Store.auto_update holds on a drift file whose server blobs are the held ones, and applies when they differ (or a newer commit changes a server file)
                auto_ran_ = []
                us.update = lambda auto=False, run=None, delay=0.0, now=None: auto_ran_.append(auto)
                assert us.auto_update(time.time() + 10 * UPDATE_RETRY, cfg=os.path.join(ut_, "none.json")) == "hold" and auto_ran_ == []
                open(os.path.join(sd_, ".rotator-drift.json"), "w").write(json.dumps({"differing": ["usage-history.py"], "ref": "origin/main fff9999aaa", "serverBlobs": {"usage-history.py": "b1", "dashboard_settings.py": None}}))      # an unrelated newer commit: the same server files
                assert us.auto_update(time.time() + 10 * UPDATE_RETRY, cfg=os.path.join(ut_, "none.json")) == "hold" and auto_ran_ == []
                open(os.path.join(sd_, ".rotator-drift.json"), "w").write(json.dumps({"differing": ["usage-history.py"], "ref": "origin/main abc1234def", "serverBlobs": {"usage-history.py": "b2", "dashboard_settings.py": None}}))      # the same commit label, but a server file differs
                assert us.auto_update(time.time() + 10 * UPDATE_RETRY, cfg=os.path.join(ut_, "none.json")) == "apply" and auto_ran_ == [True]
                open(os.path.join(sd_, ".rotator-drift.json"), "w").write(json.dumps({"differing": ["usage-history.py"], "ref": "origin/main abc1234def"}))      # a drift file from an older rotator-sync (no blobs): the commit decides
                assert us.auto_update(time.time() + 10 * UPDATE_RETRY, cfg=os.path.join(ut_, "none.json")) == "hold"
                open(os.path.join(sd_, ".rotator-drift.json"), "w").write(json.dumps({"differing": ["usage-history.py"], "ref": "origin/main abc1234def", "serverBlobs": {"usage-history.py": "b1", "dashboard_settings.py": None}}))
                good_pc_ = open(PCACHE, "rb").read()
                open(PCACHE, "wb").write(b"{not json")      # a cache that cannot be parsed is not "no hold": nothing is installed
                auto_ran_.clear()
                assert us.auto_update(time.time() + 10 * UPDATE_RETRY, cfg=os.path.join(ut_, "none.json")) == "wait" and auto_ran_ == []
                # ... and says so once an hour, not at every sample; the outcomes that need no cache (nothing differs, autoUpdate off, something else running) are not "wait" and log nothing
                logs_, applog_keep_ = [], applog
                globals()["applog"] = lambda m: logs_.append(m)
                try:
                    us.wait_logged = 0.0
                    for _ in range(3):
                        assert us.auto_update(time.time() + 10 * UPDATE_RETRY, cfg=os.path.join(ut_, "none.json")) == "wait"
                    assert len(logs_) == 1 and "cannot be read" in logs_[0], logs_
                    us.wait_logged = time.time() - 3601
                    assert us.auto_update(time.time() + 10 * UPDATE_RETRY, cfg=os.path.join(ut_, "none.json")) == "wait" and len(logs_) == 2, logs_
                    open(os.path.join(ut_, "off.json"), "w").write('{"autoUpdate": false}')
                    us.wait_logged = 0.0
                    assert us.auto_update(1, cfg=os.path.join(ut_, "off.json")) == "manual"
                    us.refreshing.acquire()
                    assert us.auto_update(1, cfg=os.path.join(ut_, "none.json")) == "wait"
                    us.refreshing.release()
                    drift_now_ = open(os.path.join(sd_, ".rotator-drift.json")).read()
                    open(os.path.join(sd_, ".rotator-drift.json"), "w").write(json.dumps({"differing": []}))
                    assert us.auto_update(1, cfg=os.path.join(ut_, "none.json")) == "none"
                    open(os.path.join(sd_, ".rotator-drift.json"), "w").write(drift_now_)
                    assert len(logs_) == 2 and us.wait_logged == 0.0, logs_      # decided without reading the cache: no complaint about it
                finally:
                    globals()["applog"] = applog_keep_
                open(PCACHE, "wb").write(good_pc_)
                # a clear that could not take the cache lock at the server's start is retried by the sampler's next auto_update (lock wait: 3 s)
                hcc_ = json.loads(good_pc_)
                hcc_["update_hold"] = dict(hcc_["update_hold"], code=server_build_id())      # the hold is on the code this very process runs
                save_pcache(hcc_)
                waits_, lock_keep_ = [], pcache_lock
                globals()["pcache_lock"] = lambda wait=None: (waits_.append(wait), (_ for _ in ()).throw(TimeoutError("busy")))[1]
                try:
                    assert clear_update_hold() is False and "update_hold" in load_pcache() and waits_ == [3], waits_
                finally:
                    globals()["pcache_lock"] = lock_keep_
                us.auto_update(time.time(), cfg=os.path.join(ut_, "none.json"))
                assert "update_hold" not in load_pcache(), load_pcache()
                open(PCACHE, "wb").write(good_pc_)
                del us.update
                globals()["read_server_sig"] = lambda: SERVER_SIG
                us.restart_why = ""
                # Update now after that failed restart: nothing is left to pull, but the files on disk are not the ones this server loaded, so the restart is tried again
                globals()["read_server_sig"] = lambda: SERVER_SIG + b"newer"
                us.restart = lambda: (ub_.append("restart"), True)[1]
                ub_.clear()
                res_ = us.update(run=fake_run(0, "Already up to date.\n"), delay=0)
                end_ = time.time() + 5
                while "restart" not in ub_ and time.time() < end_:
                    time.sleep(0.02)
                assert res_["restart"] is True and ub_ == ["restart"] and us.refreshing.locked(), res_
                us.refreshing.release()
                res_ = us.update(run=fake_run(1, "rotator-sync: the update failed (OSError: x); every file was put back as it was\n"), delay=0, now=1000)
                assert res_["restart"] is False and not us.refreshing.locked()                              # a failed pull restarts nothing, whatever is on disk
                files_ = ", ".join("windows/file%02d.py" % n for n in range(30))                           # a list longer than the old 300-character cut of the log line
                res_ = us.update(run=fake_run(1, "rotator-sync: the update failed (OSError: x); these could not be put back, restore them from their .bak-sync-20261209-120000 copies: %s\n" % files_), delay=0, now=1001)
                assert res_["text"] == "The update failed and some files could not be put back; restore them from their .bak-sync-20261209-120000 copies: " + files_ and "windows/file29.py" in open(APPLOG).read().split("update output: ")[-1], res_
                globals()["read_server_sig"] = lambda: SERVER_SIG
                # a pull killed at its time limit: the forced drift check (whose --check runs rotator-sync's journal recovery) runs at once
                NEUTRAL_ = "The update did not finish (TimeoutExpired); it is not known whether any file was replaced. See .usage-app-log.txt, or run rotator-sync --check."
                def timed_out_(argv, timeout, **kw):
                    raise subprocess.TimeoutExpired(argv, timeout)
                dc_ = []
                us.drift_check = lambda now, here=None, py=None, force=False, fetch=False, out=None, nofetch=False: dc_.append((now, force, fetch, nofetch))      # the check did not complete (nothing in `out`)
                res_ = us.update(run=timed_out_, delay=0, now=777)
                assert res_["outcome"] == "error" and dc_ == [(777, True, False, True)] and not us.refreshing.locked() and UPDATE["state"] == "failed"      # forced, and not fetching
                assert res_["text"] == NEUTRAL_ and UPDATE["text"] == res_["text"] and us.blob["update"]["state"] == "failed" and us.blob["update"]["text"] == res_["text"], res_      # not known whether anything changed
                us.update(run=fake_run(1, "x\n"), delay=0, now=778)
                assert dc_ == [(777, True, False, True)]                                                     # an ordinary failure does not
                # the check ran and printed nothing, or only a line that is not about the journal: still not known (a pull killed after its last swap and its journal delete leaves no journal either)
                for rec_out_ in ("\n", "rotator-sync: nothing to pull, live already matches the ref\n"):
                    us.drift_check = lambda now, here=None, py=None, force=False, fetch=False, out=None, nofetch=False, o_=rec_out_: out.append(o_)
                    assert us.update(run=timed_out_, delay=0, now=777)["text"] == NEUTRAL_ and "Nothing was changed" not in UPDATE["text"]
                # the recovery check's journal lines are the answer, scrubbed and capped; "Nothing was changed" is never said
                for rec_out_, want_ in (("\nrotator-sync: an interrupted update's journal showed no swap left to undo; it was removed\n", "journal showed no swap left to undo; it was removed"),
                                        ("\nrotator-sync: warning: could not delete the update journal x (OSError: y)\n", "could not delete the update journal x"),
                                        ("rotator-sync: recovered an interrupted update: 2 file(s) put back; restore by hand: usage-history.py\n", "restore by hand: usage-history.py"),
                                        ("rotator-sync: recovered an interrupted update: 2 file(s) put back\n", "2 file(s) put back")):
                    us.drift_check = lambda now, here=None, py=None, force=False, fetch=False, out=None, nofetch=False, o_=rec_out_: out.append(o_)
                    res_ = us.update(run=timed_out_, delay=0, now=780)
                    assert res_["outcome"] == "error" and res_["text"].startswith("The update did not finish (TimeoutExpired). ") and want_ in res_["text"] and "Nothing was changed" not in res_["text"] and "not known" not in res_["text"] and UPDATE["text"] == res_["text"], res_
                us.drift_check = lambda now, here=None, py=None, force=False, fetch=False, out=None, nofetch=False: out.append("rotator-sync: warning: could not delete the update journal " + "x" * 2000 + "\n")
                assert len(us.update(run=timed_out_, delay=0, now=780)["text"]) < 1000                          # capped
                # the killed pull's partial output and the recovery output go to the log, scrubbed
                def timed_out_out_(argv, timeout, **kw):
                    raise subprocess.TimeoutExpired(argv, timeout, "replaced a.py\n".encode("utf-8"), b"rotator-sync: token sk-ant-SECRET123 in use\n\xff")
                us.drift_check = lambda now, here=None, py=None, force=False, fetch=False, out=None, nofetch=False: out.append("rotator-sync: recovered an interrupted update: 1 file(s) put back\n")
                us.update(run=timed_out_out_, delay=0, now=782)
                log_ = open(APPLOG).read()
                assert "update output (timed out): replaced a.py | rotator-sync: token [redacted] in use" in log_ and "SECRET123" not in log_ and "update recovery output: rotator-sync: recovered an interrupted update: 1 file(s) put back" in log_, log_[-600:]
                # a pull that replaced nothing but recovered an earlier one's journal with "restore by hand": the note reaches the answer and the recorded update (the banner)
                res_ = us.update(run=fake_run(0, "Already up to date.\nrotator-sync: recovered an interrupted update: 1 file(s) put back; restore by hand: x.py\n"), delay=0, now=782)
                assert res_["outcome"] == "ok" and "restore by hand: x.py" in res_["text"] and not res_["restart"], res_
                assert "restore by hand: x.py" in " ".join(load_pcache()["updated"]["notes"]), load_pcache().get("updated")
                us.drift_check = lambda now, here=None, py=None, force=False, fetch=False, out=None, nofetch=False: 1 / 0
                assert us.update(run=timed_out_, delay=0, now=779)["outcome"] == "error" and "recovery check failed: ZeroDivisionError" in open(APPLOG).read() and not us.refreshing.locked()      # best effort
                del us.drift_check
                us.restart = lambda: 1 / 0
                us.update(run=fake_run(0, "replaced usage-history.py\n"), delay=0)
                end_ = time.time() + 5
                while us.refreshing.locked() and time.time() < end_:
                    time.sleep(0.02)
                assert not us.refreshing.locked() and "restart failed: ZeroDivisionError" in open(APPLOG).read()
                # an exception nothing above expects (not OSError / SubprocessError): the banner must not stay "Updating", and the lock comes back
                def odd_(argv, timeout, **kw):
                    raise KeyError("boom")
                try:
                    us.update(run=odd_, delay=0, now=900)
                    assert False, "the exception must reach the caller"
                except KeyError:
                    pass
                assert UPDATE["state"] == "failed" and UPDATE["text"] == "The update stopped unexpectedly (KeyError)." and UPDATE["restart"] is False and not us.refreshing.locked()
                assert us.blob["update"]["state"] == "failed" and us.blob["update"]["text"] == "The update stopped unexpectedly (KeyError)." and us.blob["serverStale"] is False
                # whatever raises before the pull starts (publishing the state, reading the drift file) is inside the same try: the lock comes back and the banner says failed, not "Updating" for good
                rd_keep_ = globals()["read_drift"]
                pu_keep_ = us.publish_update
                try:
                    for pu_stub_ in (None, lambda: None):      # read_drift raising inside publish_update (the first call), then at the drift read after it
                        UPDATE.update(state="idle", text="", restart=False)
                        globals()["read_drift"] = lambda: 1 / 0
                        if pu_stub_:
                            us.publish_update = pu_stub_
                        try:
                            us.update(run=fake_run(0, "Already up to date.\n"), delay=0, now=901)
                            assert False, "the exception must reach the caller"
                        except ZeroDivisionError:
                            pass
                        assert not us.refreshing.locked() and UPDATE["state"] == "failed" and UPDATE["text"] == "The update stopped unexpectedly (ZeroDivisionError)." and UPDATE["restart"] is False, (UPDATE, pu_stub_)
                finally:
                    globals()["read_drift"] = rd_keep_
                    us.publish_update = pu_keep_
                    del us.publish_update
                # only the page changed: no restart, the page is rebuilt, the lock is back
                ub_.clear()
                res_ = us.update(run=fake_run(0, "replaced usage-sim.js\n"), delay=0)
                assert res_["restart"] is False and ub_ == ["rebuild"] and not us.refreshing.locked() and UPDATE["state"] == "idle"
                assert load_pcache()["updated"]["notes"] == []                                              # nothing was left to do
                # an automatic update keeps rotator-sync's follow-up lines (and only those) in the record, for the banner and Settings: nothing else shows them once the text is cleared
                us.update(auto=True, run=fake_run(0, "replaced a.ps1\nrotator-sync: the usage dashboard's page is updated\nrotator-sync: the rotate proxy's files changed; stop the running proxy (Task Scheduler task \"P\") and it is relaunched\n"), delay=0, now=2000)
                nt_ = load_pcache()["updated"]["notes"]
                assert load_pcache()["updated"]["at"] == 2000 and len(nt_) == 1 and nt_[0].startswith("rotator-sync: the rotate proxy's files changed") and UPDATE["text"] == "", nt_
                # a failed pull: nothing restarts, the reason is kept, and the same files are not tried again by themselves for a while (the hold of the checks above is settled: this is the plain backoff)
                c_ = load_pcache()
                c_.pop("update_hold", None)
                save_pcache(c_)
                res_ = us.update(run=fake_run(1, "rotator-sync: the update failed (OSError: x); every file was put back as it was\n"), delay=0, now=1000)
                assert res_["outcome"] == "error" and "every file was put back" in res_["text"] and UPDATE["state"] == "failed" and not us.refreshing.locked()
                assert load_pcache()["update_try"] == {"at": 1000, "ok": False, "sig": "usage-history.py"}
                us.update = lambda auto=False, now=None: ub_.append(("auto", auto)) or {}
                ub_.clear()
                open(os.path.join(ut_, "rotator.local.json"), "w").write("{}")
                assert us.auto_update(1000 + 60, os.path.join(ut_, "rotator.local.json")) == "backoff" and not ub_
                assert us.auto_update(1000 + UPDATE_RETRY + 1, os.path.join(ut_, "rotator.local.json")) == "apply" and ub_ == [("auto", True)]
                ub_.clear()
                us.refreshing.acquire()
                assert us.auto_update(1000 + UPDATE_RETRY + 1, os.path.join(ut_, "rotator.local.json")) == "wait" and not ub_              # a switch is running
                us.refreshing.release()
                us.plock("grok").acquire()
                assert us.auto_update(1000 + UPDATE_RETRY + 1, os.path.join(ut_, "rotator.local.json")) == "wait" and not ub_              # a refresh is running
                us.plock("grok").release()
                open(os.path.join(ut_, "rotator.local.json"), "w").write('{"autoUpdate": false}')
                assert us.auto_update(1000 + UPDATE_RETRY + 1, os.path.join(ut_, "rotator.local.json")) == "manual" and not ub_
                open(os.path.join(sd_, ".rotator-drift.json"), "w").write(json.dumps({"differing": []}))
                assert us.auto_update(5, os.path.join(ut_, "rotator.local.json")) == "none"
                del us.update
                # busy: a switch or reset (the exclusive lock) or a refresh (a provider lock) is running: nothing is pulled, and the lock is given back
                runs_.clear()
                us.refreshing.acquire()
                assert us.update(run=fake_run(0, ""), delay=0)["outcome"] == "busy" and not runs_
                us.refreshing.release()
                us.plock("codex").acquire()
                assert us.update(run=fake_run(0, ""), delay=0)["outcome"] == "busy" and not runs_ and not us.refreshing.locked()
                us.plock("codex").release()
                # no rotator-sync next to the dashboard
                os.remove(os.path.join(ut_, "rotator-sync.py"))
                assert us.update(run=fake_run(0, ""), delay=0)["outcome"] == "error" and not runs_
                # run from a git checkout: neither the button nor the automatic update touches it
                open(os.path.join(ut_, "rotator-sync.py"), "w").write("")
                os.makedirs(os.path.join(ut_, "gitcopy"))
                open(os.path.join(ut_, ".git"), "w").write("gitdir: x")
                assert us.update(run=fake_run(0, "replaced usage-history.py"), delay=0) == {"outcome": "error", "text": UPDATE_CHECKOUT, "restart": False} and not runs_ and not us.refreshing.locked()
                open(os.path.join(sd_, ".rotator-drift.json"), "w").write(json.dumps({"differing": ["usage-history.py"]}))
                assert us.auto_update(1, os.path.join(ut_, "rotator.local.json")) == "checkout"
                os.remove(os.path.join(ut_, ".git"))
                os.remove(os.path.join(ut_, "rotator-sync.py"))
                # POST /api/update
                ups_ = Store.__new__(Store)
                ups_.lock, ups_.refreshing, ups_.blob = threading.RLock(), threading.Lock(), {}
                answers_ = [{"outcome": "ok", "text": "Updated 1 file.", "restart": True}, {"outcome": "busy", "text": "x", "restart": False}, {"outcome": "error", "text": "y", "restart": False}, None]
                got_ = []

                def fake_upd(auto=False, delay=0.0):
                    got_.append(delay)
                    a_ = answers_.pop(0)
                    if a_ is None:
                        raise RuntimeError("boom")
                    return a_
                ups_.update = fake_upd
                usrv = __import__("http.server").server.ThreadingHTTPServer(("127.0.0.1", 0), __import__("http.server").server.BaseHTTPRequestHandler)
                uport = usrv.server_address[1]
                usrv.RequestHandlerClass = make_handler(ups_, uport)
                threading.Thread(target=usrv.serve_forever, daemon=True).start()
                try:
                    def upost_(app="1", host=None, body=b""):
                        cn = hc_.HTTPConnection("127.0.0.1", uport, timeout=10)
                        cn.request("POST", "/api/update", body, dict({"Host": host or "127.0.0.1:%d" % uport}, **({"X-Quota-App": app} if app else {})))
                        r = cn.getresponse()
                        out = (r.status, json.loads(r.read() or b"null") if r.status != 403 else None)
                        cn.close()
                        return out
                    assert upost_(app=None)[0] == 403 and upost_(host="evil.example")[0] == 403 and not got_
                    assert upost_(body=b"{}") == (200, {"outcome": "ok", "text": "Updated 1 file.", "restart": True, "waitS": 145}) and got_ == [1.0] and restart_wait_s() == RESTART_READY_WAIT + RESTART_PORT_WAIT + 15 == 145       # the restart waits a second: the answer is out first
                    assert upost_()[0] == 409 and upost_()[0] == 500 and upost_()[0] == 500
                    cn_u = hc_.HTTPConnection("127.0.0.1", uport, timeout=10)
                    cn_u.request("GET", "/api/data", headers={"Host": "127.0.0.1:%d" % uport})
                    r_u = cn_u.getresponse()
                    r_u.read()
                    assert r_u.getheader("X-Server-Pid") == str(os.getpid())                              # which process answered: the installer compares it with .server-pid-<port>
                    for p_ in ("/", "/dashboard"):                                                         # the app window opens /dashboard; / keeps working
                        cn_u.request("GET", p_, headers={"Host": "127.0.0.1:%d" % uport})
                        r_u = cn_u.getresponse()
                        r_u.read()                                                                     # HERE is a scratch folder here, so the page is empty: check the route, not the text
                        assert r_u.status == 200 and r_u.getheader("Content-Type", "").startswith("text/html"), p_
                    cn_u.close()
                finally:
                    usrv.shutdown()
                    usrv.server_close()
            finally:
                globals().update(keep_u_)
                UPDATE.update(state="idle", text="")
        open(cfg, "w").write(json.dumps({"codexRedeemScript": scr}))
        assert redeem_script(cfg) == scr
        open(cfg, "w").write(json.dumps({"codexRedeemScript": os.path.join(td, "missing.py")}))
        assert redeem_script(cfg) is None                                                                            # configured but missing: no action
        assert build(cb, 1794500100, {}, False, {"canReset": redeem_script(cfg) is not None})["providers"][0]["canReset"] is False       # ... so the blob hides the button
        open(cfg, "w").write("not json")
        assert redeem_script(cfg) is None
        os.makedirs(os.path.join(td, "homes", "A")), os.makedirs(os.path.join(td, "homes", "B")), open(os.path.join(td, "homes", "x.txt"), "w").close()
        assert codex_homes(td) == ["A", "B"]
    assert build(cb, 1794500100, {}, False, {"canReset": True})["providers"][0]["canReset"] is True
    assert "canReset" not in build([{"t": 1, "s": {"A": {"w": 0.1, "wr": 9}}}], 5, {}, False, {"canReset": True})["providers"][0]
    r = reset_result
    assert r("A", {"status": "no_credit"}) == {"outcome": "noCredit", "text": "Seat A has no banked reset to apply."}
    assert r("A", {"status": "redeemed", "outcome": "redeemed"})["outcome"] == "redeemed" and r("A", {"status": "redeemed", "outcome": {"x": 1}})["outcome"] == "redeemed"
    assert r("A", {"status": "redeemed", "outcome": "already_redeemed"})["outcome"] == "alreadyRedeemed" and r("A", {"status": "redeemed", "outcome": "NothingToReset"})["outcome"] == "nothingToReset"
    e = r("A", {"status": "error", "error": "consume failed: " + "x" * 80 + " " + "ab" * 400})
    assert e["outcome"] == "error" and len(e["text"]) < 220 and "x" * 40 not in e["text"] and r("A", None)["outcome"] == "error" and r("A", {"status": "checked"})["outcome"] == "error"
    rd = {"status": "checked", "rate_limits_before": {"banked_reset_credits": 2, "banked_reset_details": [{"title": "Full reset", "expires_at": 1796166737}, {"title": "n"}],
                                                   "primary": {"used_percent": 40, "resets_at": 1794510000}, "secondary": {"used_percent": 7, "resets_at": 1795000000}}}
    cs = codex_seat_from_read(rd["rate_limits_before"], 1794500000)
    assert cs == {"ts": 1794500000, "w": 0.07, "wr": 1795000000, "wp": WEEK, "s": 0.4, "sr": 1794510000, "sp": 18000, "banked": 2, "bankedList": [{"title": "Full reset", "expiresAt": 1796166737}]}, cs
    assert codex_seat_from_read({"primary": {"used_percent": 5, "resets_at": 9}, "secondary": {}}, 1)["w"] == 0.05 and codex_seat_from_read({}, 1) is None and codex_seat_from_read(None, 1) is None
    calls, comm = [], []

    class Proc:
        def __init__(self, out, rc=0, gate=None):
            self.out, self.returncode, self.gate = out, rc, gate

        def communicate(self, *a, **kw):
            comm.append((a, kw))
            if self.gate:
                self.gate.wait(5)
            return self.out, None

    def fake(argv, **kw):
        calls.append((argv, kw))
        return Proc(json.dumps({"status": "redeemed", "outcome": "redeemed", "token": "SECRET"} if "--confirm" in argv else rd).encode())
    t0 = time.time()
    res, ok_, new = run_reset("A", "/x/redeem.py", fake)
    assert res == {"outcome": "redeemed", "text": "Reset applied to seat A."} and ok_ is True and "SECRET" not in json.dumps(res)
    assert dict(new, ts=0) == dict(cs, ts=0) and new["ts"] > t0                     # the reading's time is after the read, not before the reset
    assert calls[0][0] == PY + ["/x/redeem.py", "--account", "A", "--confirm"] and calls[1][0] == PY + ["/x/redeem.py", "--account", "A"]
    assert all(k["stdin"] == subprocess.DEVNULL and k["stdout"] == subprocess.PIPE and "timeout" not in k for _, k in calls)
    assert all(k["creationflags"] == (0x08000040 if os.name == "nt" else 0) for _, k in calls)
    assert len(comm) == 2 and all(c == ((), {}) for c in comm)                       # never a timeout: the script is never killed
    def boom(argv, **kw):
        raise OSError("no python")
    assert run_reset("A", "/x", boom) == ({"outcome": "error", "text": "The reset did not go through: OSError."}, True, None)    # never started: settled
    j_ = run_reset("A", "/x", lambda argv, **kw: Proc(b"<html>", 3) if "--confirm" in argv else Proc(b"{}"))
    assert j_[0]["outcome"] == "error" and "unconfirmed" in j_[0]["text"] and j_[1] is False and j_[2] is None
    for rep_, ok_ in (({"status": "no_credit"}, True), ({"status": "redeemed", "outcome": "already_redeemed"}, True), ({"status": "error", "error": "consume timed out"}, False)):
        assert run_reset("A", "/x", lambda argv, **kw: Proc(json.dumps(rep_).encode()))[1] is ok_, rep_

    class Lost(Proc):
        def communicate(self, *a, **kw):
            raise BrokenPipeError()
    assert run_reset("A", "/x", lambda argv, **kw: Lost(b""))[1] is False
    calls.clear()
    def once(argv, **kw):
        if "--confirm" in argv:
            return fake(argv, **kw)
        raise OSError("gone")
    assert run_reset("A", "/x", once) == ({"outcome": "redeemed", "text": "Reset applied to seat A."}, True, None)         # the follow-up read failing keeps the result
    # B: a script that outlives RESET_TIMEOUT is not killed: "running", and its thread keeps `refreshing` until it ends, then releases it
    keep = {k: globals()[k] for k in ("HIST", "PCACHE", "APPLOG", "RESET_TIMEOUT")}
    with tempfile.TemporaryDirectory() as td:
        try:
            globals().update(HIST=os.path.join(td, "h.jsonl"), PCACHE=os.path.join(td, "p.json"), APPLOG=os.path.join(td, "app.log"), RESET_TIMEOUT=0.3)
            cst = Store.__new__(Store)
            cst.lock, cst.refreshing, cst.hist, cst.rebuild = threading.RLock(), threading.Lock(), [], lambda now: None
            gate = threading.Event()

            def slow(argv, **kw):
                return Proc(json.dumps({"status": "redeemed", "outcome": "redeemed"} if "--confirm" in argv else rd).encode(), gate=gate if "--confirm" in argv else None)
            cst.refreshing.acquire()
            assert cst.codex_reset("A", "/x", slow) == {"outcome": "running", "text": RESET_RUNNING} and cst.refreshing.locked()
            time.sleep(0.3)
            assert cst.refreshing.locked()                                   # still running: the lock stays taken
            gate.set()
            end = time.time() + 5
            while cst.refreshing.locked() and time.time() < end:
                time.sleep(0.05)
            assert not cst.refreshing.locked() and "seat A -> redeemed" in open(APPLOG).read()
            globals()["RESET_TIMEOUT"] = 30                                  # every call below must finish in time: 0.3 s was only for the "running" case, and a busy machine outran it
            cst.refreshing.acquire()                                         # in time: the result itself, and the caller keeps the lock
            assert cst.codex_reset("A", "/x", fake)["outcome"] == "redeemed" and cst.refreshing.locked()
            cst.refreshing.release()
            # the reading saved after a reset copies its seat list from the newest SAMPLED record, never a --backfill ("b") one, which lists only the seats the
            # logs showed: rollout_records drops the seats a sampled record lacks, so a partial copy would drop B from the chart
            hb_ = cst.hist
            cst.hist = [{"t": 1, "codex": {"A": {"ts": 1, "w": 0.1, "banked": 3}, "B": {"ts": 1, "w": 0.2}}}, {"t": 2, "b": 1, "codex": {"A": {"ts": 2, "w": 0.1}}}]
            cst.hist[0]["codex"]["A"]["lg"] = 7              # the time of the home's last login stays on the seat through a reset
            assert cst.codex_reset_job("A", "/x", fake)["outcome"] == "redeemed" and cst.hist[-1]["codex"]["A"]["lg"] == 7 and set(cst.hist[-1]["codex"]) == {"A", "B"}, cst.hist[-1]
            cst.hist = hb_
            with pcache_txn() as c_:
                c_["codex_pending"] = {}
            # B: an unclear Codex answer keeps the seat marked (the script mints a new claim each run): no retry, and no reading lifts the mark;
            # only the script's clear answer or the user's Clear does (an "await" mark, case D below, is the one a reading lifts)
            assert load_pcache().get("codex_pending") == {}
            cst.hist = [{"t": 1, "codex": {"A": {"ts": 1, "w": 0.1, "banked": 3}}}]
            seen_ = []

            def crash(argv, **kw):
                seen_.append((argv, load_pcache().get("codex_pending")))
                return Proc(b"Traceback", 1) if "--confirm" in argv else Proc(b"{}")
            r_ = cst.codex_reset("A", "/x", crash)
            assert r_["outcome"] == "error" and "unconfirmed" in r_["text"] and "use Clear" in r_["text"] and "A" in seen_[0][1] and "A" in load_pcache()["codex_pending"]
            n_ = len(seen_)
            r_ = cst.codex_reset("A", "/x", crash)
            assert "is unconfirmed" in r_["text"] and "Clear" in r_["text"] and len(seen_) == n_                  # refused: the script does not run again
            assert build([{"t": 1, "codex": {"A": {"ts": 1, "w": 0.1, "banked": 3}}}], 5, {}, False, {"canReset": True, "codexPending": {"A": "id1"}})["providers"][0]["accounts"][0]["resetPending"] is True
            # a reading straight after the unclear answer, even one whose count dropped, does not lift it; nor does a later sample
            # a Clear names the mark the page showed (its id): the right id clears; a mark replaced by a newer reset (new id) is refused and stays; a mark from before ids existed is cleared by ""
            pid1 = load_pcache()["codex_pending"]["A"]["id"]
            assert pid1 and build([{"t": 1, "codex": {"A": {"ts": 1, "w": 0.1, "banked": 3}}}], 5, {}, False, {"canReset": True, "codexPending": {"A": pid1}})["providers"][0]["accounts"][0]["resetPendingId"] == pid1
            assert cst.codex_reset_clear("A", "stale") == {"outcome": "error", "text": "That pending reset changed; reload to see it."} and load_pcache()["codex_pending"]["A"]["id"] == pid1
            assert cst.codex_reset_clear("A", None)["outcome"] == "error" and cst.codex_reset_clear("A", "")["outcome"] == "error" and "A" in load_pcache()["codex_pending"]   # an id-less clear does not take an id'd mark
            assert cst.codex_reset_clear("A", pid1) =={"outcome": "ok", "text": "Cleared. Apply reset is back on seat A."} and load_pcache()["codex_pending"] == {}
            with pcache_txn() as c_:
                c_["codex_pending"] = {"A": {"at": 1}}                                                                  # written by a version before ids: id ""
            assert cst.codex_reset_clear("A", "x")["outcome"] == "error" and "A" in load_pcache()["codex_pending"]
            assert cst.codex_reset_clear("A", "")["outcome"] == "ok" and load_pcache()["codex_pending"] == {}
            with pcache_txn() as c_:
                c_["codex_pending"] = {"A": {"at": 1}}
            assert build([{"t": 1, "codex": {"A": {"ts": 1, "w": 0.1, "banked": 3}}}], 5, {}, False, {"canReset": True, "codexPending": {"A": ""}})["providers"][0]["accounts"][0]["resetPendingId"] == ""
            assert cst.codex_reset_clear("A", None)["outcome"] == "ok" and load_pcache()["codex_pending"] == {}         # a page from before ids sends no requestId: it still clears a legacy mark
            cst.codex_reset("A", "/x", crash)
            new1 = load_pcache()["codex_pending"]["A"]["id"]
            assert cst.codex_reset_clear("A", new1)["outcome"] == "ok"
            cst.codex_reset("A", "/x", crash)
            new2 = load_pcache()["codex_pending"]["A"]["id"]                                                            # cleared and replaced by a newer reset: the first page's Clear must not drop it
            assert new2 != new1 and cst.codex_reset_clear("A", new1)["outcome"] == "error" and load_pcache()["codex_pending"]["A"]["id"] == new2
            assert cst.codex_reset_clear("A", new2)["outcome"] == "ok" and load_pcache()["codex_pending"] == {}
            r_ = cst.codex_reset("A", "/x", lambda argv, **kw: Proc(b"?", 1) if "--confirm" in argv else Proc(json.dumps(dict(rd, rate_limits_before=dict(rd["rate_limits_before"], banked_reset_credits=1))).encode()))
            assert "unconfirmed" in r_["text"] and "A" in load_pcache()["codex_pending"]                              # the read showed 3 -> 1: still marked
            stub = {k: globals()[k] for k in ("read_claude", "read_codex", "fetch_grok", "read_gemini", "read_gemini_api", "fetch_muse", "fetch_kimi")}
            NOAPI_ = lambda now_: (None, None)      # Antigravity's own login is never read here (this PC may have one): the language-server fallback is what the stubs below replace
            try:
                globals().update(read_claude=lambda: {}, read_codex=lambda *a_, **k_: ({"A": {"ts": int(time.time()) + 5, "w": 0.1, "banked": 0}}, {}),
                                 fetch_grok=lambda now_: (None, None), read_gemini_api=NOAPI_, fetch_muse=NOAPI_, fetch_kimi=NOAPI_, read_gemini=lambda now_: (None, "x"))
                sample(time.time(), True)
            finally:
                globals().update(stub)
            assert "A" in load_pcache()["codex_pending"] and "reconciled" not in open(APPLOG).read()
            # an unexpected exception in the Grok or Gemini read becomes that provider's note: the Claude and Codex parts of the sample are still returned
            def boom_(*a_, **k_):
                raise RuntimeError("boom")
            try:
                keep_gone0_ = codex_homes_gone
                globals().update(read_claude=lambda: {"X": {"ts": 1, "w": 0.1}}, read_codex=lambda *a_, **k_: ({}, {}), fetch_grok=boom_, read_gemini_api=NOAPI_, fetch_muse=NOAPI_, fetch_kimi=NOAPI_, read_gemini=boom_,
                                 codex_homes_gone=lambda *a_: True)
                rs_ = sample(time.time(), True)
            finally:
                globals().update(stub, codex_homes_gone=keep_gone0_)
            assert rs_["s"] == {"X": {"ts": 1, "w": 0.1}} and rs_["grok"]["grok"] == {"ok": False, "note": "Grok usage unavailable (RuntimeError)"}, rs_
            # no Codex home left: the sample records an empty Codex snapshot, and latest_of takes it over the older seats (the removed accounts leave the page)
            assert rs_["codex"] == {}, rs_
            assert seats_of(latest_of([{"t": 1, "codex": {"A": {"ts": 1, "w": 0.1}}}, rs_], "codex"), "codex") == {}
            # an empty read is recorded only when no home provably exists: a homes folder that cannot be listed for a moment records nothing
            hd_ = os.path.join(tempfile.mkdtemp(), ".codex")
            assert codex_homes_gone(hd_)                                                   # no homes folder at all
            os.makedirs(os.path.join(hd_, "homes"))
            assert codex_homes_gone(hd_)                                                   # an empty one
            os.makedirs(os.path.join(hd_, "homes", "A"))
            assert not codex_homes_gone(hd_)                                               # a home left
            shutil.rmtree(os.path.join(hd_, "homes", "A"))
            os.makedirs(os.path.join(hd_, "homes", ".removed"))
            os.makedirs(os.path.join(hd_, "homes", ".pending"))
            assert codex_homes_gone(hd_)                                                   # only the Settings panel's .removed / .pending: still no home
            os.makedirs(os.path.join(hd_, "homes", "B"))
            assert not codex_homes_gone(hd_)                                               # a real home beside them
            shutil.rmtree(os.path.join(hd_, "homes", "B"))
            shutil.rmtree(os.path.join(hd_, "homes"))
            open(os.path.join(hd_, "homes"), "w").close()                                  # listing fails (here: not a folder): not proof of removal
            assert not codex_homes_gone(hd_)
            shutil.rmtree(os.path.dirname(hd_))
            keep_gone_ = codex_homes_gone
            try:
                globals().update(read_claude=lambda: {}, read_codex=lambda *a_, **k_: ({}, {}), fetch_grok=lambda now_: (None, None),
                                 read_gemini_api=NOAPI_, fetch_muse=NOAPI_, fetch_kimi=NOAPI_, read_gemini=lambda now_: (None, "x"), codex_homes_gone=lambda *a_: False)
                assert "codex" not in sample(time.time(), True)
            finally:
                globals().update(stub, codex_homes_gone=keep_gone_)
            # and the session-log import does not carry the removed seat past that empty snapshot
            ev_ = [(rs_["t"] + 600, "B", {"w": (0.2, rs_["t"] + 9999, 10080)})]
            rr_ = rollout_records(ev_, set(), False, [{"t": 1, "codex": {"A": {"ts": 1, "w": 0.1}}}, rs_])
            assert rr_ and all(set(r["codex"]) == {"B"} for r in rr_), rr_
            assert rs_["muse"] == {}, rs_       # the stubbed fetch_muse found no CLI: an empty map, never a seat
            assert "muse" not in load_pcache().get("pnote", {}), load_pcache().get("pnote")        # and no plan note for an account that is gone
            assert rs_["gemini"]["antigravity"] == {"ok": False, "note": "Antigravity usage unavailable (RuntimeError)"} and "gemini read failed: RuntimeError" in open(APPLOG).read(), rs_
            # a failed Gemini read AFTER a good one is recorded too (ok False): the history shows the outage, which carry_good and the rates need
            try:
                globals().update(read_claude=lambda: {}, read_codex=lambda *a_, **k_: ({}, {}), fetch_grok=lambda now_: (None, None),
                                 read_gemini_api=NOAPI_, fetch_muse=NOAPI_, fetch_kimi=NOAPI_, read_gemini=lambda now_: ({"ts": int(now_), "plan": "Pro"}, None))
                assert sample(time.time(), True)["gemini"]["antigravity"]["ts"] > 0
                globals().update(read_gemini_api=NOAPI_, fetch_muse=NOAPI_, fetch_kimi=NOAPI_, read_gemini=lambda now_: (None, "Antigravity isn't running"))
                rg_ = sample(time.time(), True)
            finally:
                globals().update(stub)
            assert rg_["gemini"] == {"antigravity": {"ok": False, "note": "Antigravity isn't running"}}, rg_
            # the address in Antigravity's own answer is cached for the page and never recorded in the history; a good read naming none removes it; a failed read keeps it
            try:
                globals().update(read_claude=lambda: {}, read_codex=lambda *a_, **k_: ({}, {}), fetch_grok=lambda now_: (None, None),
                                 read_gemini_api=NOAPI_, fetch_muse=NOAPI_, fetch_kimi=NOAPI_, read_gemini=lambda now_: ({"ts": int(now_), "email": "ag@x.example"}, None))
                rg_ = sample(time.time(), True)
                assert load_pcache()["emails"]["gemini"] == {"antigravity": "ag@x.example"}, load_pcache().get("emails")
                assert "email" not in rg_["gemini"]["antigravity"] and "ag@x" not in json.dumps(rg_), rg_
                globals().update(read_gemini_api=NOAPI_, fetch_muse=NOAPI_, fetch_kimi=NOAPI_, read_gemini=lambda now_: (None, "Antigravity isn't running"))
                sample(time.time(), True)
                assert load_pcache()["emails"]["gemini"] == {"antigravity": "ag@x.example"}                           # not read: the cached address stays
                globals().update(read_gemini_api=NOAPI_, fetch_muse=NOAPI_, fetch_kimi=NOAPI_, read_gemini=lambda now_: ({"ts": int(now_)}, None))
                sample(time.time(), True)
                assert "antigravity" not in load_pcache()["emails"].get("gemini", {}), load_pcache().get("emails")      # read, no address: unknown, not a stale one
            finally:
                globals().update(stub)
            # Muse: a good read's plan is cached for the page; a later good read naming no plan removes it; a failed read keeps it
            keep_muse_ = fetch_muse
            try:
                globals().update(read_claude=lambda: {}, read_codex=lambda *a_, **k_: ({}, {}), fetch_grok=NOAPI_, read_gemini_api=NOAPI_, fetch_kimi=NOAPI_, read_gemini=lambda now_: (None, "x"))
                globals()["fetch_muse"] = lambda now_: ({"ts": int(now_), "s": 0.1, "plan": "Pro"}, None)
                rm_ = sample(time.time(), True)
                assert rm_["muse"]["muse"]["plan"] == "Pro" and load_pcache()["pnote"]["muse"] == "Plan: Pro", (rm_, load_pcache().get("pnote"))
                globals()["fetch_muse"] = lambda now_: ({"ok": False, "note": "Muse usage unavailable (timed out)"}, None)
                sample(time.time(), True)
                assert load_pcache()["pnote"]["muse"] == "Plan: Pro"                                                  # not read: the cached plan stays
                globals()["fetch_muse"] = lambda now_: ({"ts": int(now_), "s": 0.2}, None)
                sample(time.time(), True)
                assert "muse" not in load_pcache().get("pnote", {}), load_pcache().get("pnote")                         # read, no plan: a vanished plan does not linger
                globals()["fetch_muse"] = lambda now_: ({"ts": int(now_), "s": 0.1, "plan": "Pro"}, None)
                sample(time.time(), True)
                globals()["fetch_muse"] = lambda now_: (None, None)
                assert sample(time.time(), True)["muse"] == {} and "muse" not in load_pcache().get("pnote", {}), load_pcache().get("pnote")     # muse gone: its cached plan note goes too
            finally:
                globals().update(stub)
                globals()["fetch_muse"] = keep_muse_
            assert cst.codex_reset_clear("A", load_pcache()["codex_pending"]["A"]["id"])["outcome"] == "ok" and load_pcache()["codex_pending"] == {}
            assert cst.codex_reset_clear("A", "")["outcome"] == "error" and "cleared by hand" in open(APPLOG).read()
            r_ = cst.codex_reset("A", "/x", fake)                                                                   # a clear answer: no mark left
            assert r_["outcome"] == "redeemed" and load_pcache()["codex_pending"] == {}
            # a confirmed reset is never reported as failed because of what runs after it: a page that cannot be rebuilt (a read-only usage-dashboard.html) or a reading that
            # cannot be saved is logged and the redeemed result still returned; any other answer keeps raising (the handler's "error" line)
            keep_rebuild_, keep_save_ = cst.rebuild, save
            def deny_(*a_, **k_):
                raise PermissionError("read-only")
            try:
                cst.rebuild = deny_
                r_ = cst.codex_reset("A", "/x", fake)
                assert r_ == {"outcome": "redeemed", "text": "Reset applied to seat A."}, r_
                assert "codex reset: page rebuild after the reset failed: PermissionError: read-only" in open(APPLOG).read()
                assert load_pcache()["codex_pending"] == {}
                cst.rebuild = keep_rebuild_
                globals()["save"] = deny_
                r_ = cst.codex_reset_job("A", "/x", fake)
                assert r_ == {"outcome": "redeemed", "text": "Reset applied to seat A."}, r_
                assert "codex reset: saving the reading after the reset failed: PermissionError: read-only" in open(APPLOG).read()
                cst.rebuild = deny_
                nc_ = lambda argv, **kw: Proc(json.dumps({"status": "no_credit"}).encode()) if "--confirm" in argv else Proc(json.dumps(rd).encode())
                try:
                    cst.codex_reset_job("A", "/x", nc_)
                    assert False, "a failed rebuild after a non-redeemed answer must still raise"
                except PermissionError:
                    pass
            finally:
                cst.rebuild = keep_rebuild_
                globals()["save"] = keep_save_
            # the mark that settles a confirmed reset cannot be written (the provider cache is locked or read-only): still reported as applied, logged, and the unconfirmed mark the
            # reset began with stays (Apply stays off); for any other answer the same failure still raises
            keep_txn_ = pcache_txn
            def no_txn_(*a_, **k_):
                raise PcacheError("cache locked")
            try:
                with pcache_txn() as c_:
                    c_["codex_pending"] = {"A": {"at": 1, "id": "u"}}
                cst.rebuild = lambda now_: None
                globals()["pcache_txn"] = no_txn_
                r_ = cst.codex_reset_job("A", "/x", fake)
                assert r_ == {"outcome": "redeemed", "text": "Reset applied to seat A."}, r_
                assert "codex reset: recording the reset failed: PcacheError: cache locked" in open(APPLOG).read()
                assert load_pcache()["codex_pending"] == {"A": {"at": 1, "id": "u"}}, load_pcache()["codex_pending"]
                try:
                    cst.codex_reset_job("A", "/x", nc_)
                    assert False, "a failed mark after a non-redeemed answer must still raise"
                except PcacheError:
                    pass
            finally:
                globals()["pcache_txn"] = keep_txn_
                cst.rebuild = keep_rebuild_
            with pcache_txn() as c_:
                c_["codex_pending"] = {}
            # D: a `redeemed` (or `alreadyRedeemed`, below) answer whose follow-up read failed leaves an "await" mark (no reading to show): Apply stays off, the page says the reset was applied,
            # and the first reading newer than the mark lifts it; an older one does not; an unconfirmed mark (no "await") is never lifted by a reading
            r_ = cst.codex_reset("A", "/x", lambda argv, **kw: Proc(json.dumps({"status": "redeemed", "outcome": "redeemed"}).encode()) if "--confirm" in argv else Proc(b"?", 1))
            m_ = load_pcache()["codex_pending"]["A"]
            assert r_["outcome"] == "redeemed" and m_.get("await") is True and m_["id"] and m_["at"] > 0, m_
            ex_ = {"canReset": True, "codexPending": {"A": m_["id"]}, "codexAwait": ["A"]}
            acc_ = build([{"t": 1, "codex": {"A": {"ts": 1, "w": 0.1, "banked": 3}}}], 5, {}, False, ex_)["providers"][0]["accounts"][0]
            assert acc_["resetPending"] is True and acc_["resetAwait"] is True and acc_["resetPendingId"] == m_["id"]
            assert "resetAwait" not in build([{"t": 1, "codex": {"A": {"ts": 1, "w": 0.1, "banked": 3}}}], 5, {}, False, dict(ex_, codexAwait=[]))["providers"][0]["accounts"][0]
            rr_ = cst.codex_reset("A", "/x", fake)
            assert rr_["outcome"] == "error" and "just applied" in rr_["text"] and "A" in load_pcache()["codex_pending"]    # still refused while the mark stands, and says why
            with pcache_txn() as c_:
                c_.pop("codex_fresh", None)                                                                             # an earlier case's fresh reading would stand in for the cache's own
            keep_sample_ = sample
            try:
                for ts_, kept_ in ((m_["at"] - 5, True), (m_["at"] + 5, False)):
                    globals().update(read_claude=lambda: {}, read_codex=lambda *a_, **k_: ({"A": {"ts": ts_, "w": 0.1, "banked": 3}}, {}),
                                     fetch_grok=lambda now_: (None, None), read_gemini_api=NOAPI_, fetch_muse=NOAPI_, fetch_kimi=NOAPI_, read_gemini=lambda now_: (None, "x"))
                    sample(time.time(), True)
                    assert ("A" in load_pcache()["codex_pending"]) is kept_, (ts_, load_pcache()["codex_pending"])
                assert "seat A reading after the reset arrived; Apply back on" in open(APPLOG).read()
                with pcache_txn() as c_:
                    c_["codex_pending"] = {"A": {"at": 1, "id": "u"}}                                                   # unconfirmed: no "await"
                sample(time.time(), True)
                assert "A" in load_pcache()["codex_pending"]                                                            # the same newer reading does not lift it
                # a mark cleared and replaced by a newer reset while sample() reads: the newer mark stands, though the reading is newer than the old one
                with pcache_txn() as c_:
                    c_["codex_pending"] = {"A": {"at": 10, "id": "old", "await": True}}
                def swap_(*a_, **k_):
                    with pcache_txn() as c2_:
                        c2_["codex_pending"] = {"A": {"at": 20, "id": "new"}}
                    return {"A": {"ts": 15, "w": 0.1, "banked": 3}}, {}
                globals().update(read_codex=swap_)
                sample(time.time(), True)
                assert load_pcache()["codex_pending"] == {"A": {"at": 20, "id": "new"}}, load_pcache()["codex_pending"]
                # alreadyRedeemed (the claim landed on an earlier send) with a failed follow-up read: spent all the same, so the same await mark
                with pcache_txn() as c_:
                    c_["codex_pending"] = {}
                ar_ = cst.codex_reset("A", "/x", lambda argv, **kw: Proc(json.dumps({"status": "redeemed", "outcome": "already_redeemed"}).encode()) if "--confirm" in argv else Proc(b"?", 1))
                assert ar_["outcome"] == "alreadyRedeemed" and load_pcache()["codex_pending"]["A"].get("await") is True, load_pcache()["codex_pending"]
                # take(): a cache with no newer reading, but the session logs carry one: the merged reading lifts the mark
                am_ = load_pcache()["codex_pending"]["A"]["at"]
                globals()["sample"] = lambda now, **kw: {"t": int(now), "codex": {"A": {"ts": am_ - 50, "w": 0.1, "banked": 3}}}
                cst.hist, cst.append_rollouts, cst.mark_import = [], lambda new_: None, lambda now_: None
                cst.read_rollouts = lambda now_, cdir=None, rec=None, **kw: [{"t": am_ + 30, "codex": {"A": {"ts": am_ + 30, "w": 0.02}}}]
                cst.take(only=set())
                assert "A" not in load_pcache()["codex_pending"], load_pcache()["codex_pending"]
            finally:
                globals().update(stub)
                globals()["sample"] = keep_sample_
            assert settle_awaits({"A": {"at": 5, "id": "i", "await": True}, "B": {"at": 5, "id": "j"}, "C": "x"}, {"A": {"ts": 5}, "B": {"ts": 9}, "C": {"ts": 9}}) ==                 ({"A": {"at": 5, "id": "i", "await": True}, "B": {"at": 5, "id": "j"}, "C": "x"}, [])                   # a reading at the mark's own time is not newer
            assert settle_awaits({"A": {"at": 5, "id": "i", "await": True}, "D": {"at": 5, "id": "k", "await": True}}, {"A": {"ts": 6}}) == ({"D": {"at": 5, "id": "k", "await": True}}, ["A"])
            with pcache_txn() as c_:
                c_["codex_pending"] = {"A": {"at": 20, "id": "new"}}                                                     # the mark the race case left, which the take() case above has since lifted
            assert cst.codex_reset_clear("A", load_pcache()["codex_pending"]["A"]["id"])["outcome"] == "ok" and load_pcache()["codex_pending"] == {}
        finally:
            globals().update(keep)

    # 5: which seat is in use - the desktop app's seat by uuid (owner-uuid.txt, then meta.txt), else its .active; the CLI's .active; Codex's .active-account
    with tempfile.TemporaryDirectory() as td:
        ar, cr, ad, cx = (os.path.join(td, n) for n in ("app", "cli", "appdata", "codex"))
        for d in (os.path.join(ar, "A"), os.path.join(ar, "B"), os.path.join(ar, "C"), os.path.join(ad, "Claude"), cr, cx):
            os.makedirs(d)
        open(os.path.join(ar, "A", "owner-uuid.txt"), "w").write("u-1" + os.linesep)
        open(os.path.join(ar, "B", "meta.txt"), "w").write("name=x" + os.linesep + "uuid=u-2" + os.linesep)
        open(os.path.join(ar, "C", "owner-uuid.txt"), "w").write("u-3")
        open(os.path.join(ar, ".active"), "w").write(" C" + os.linesep)
        os.makedirs(os.path.join(ar, ".hidden"))
        open(os.path.join(ar, ".hidden", "owner-uuid.txt"), "w").write("u-9")
        open(os.path.join(cr, ".active"), "w", encoding="utf-8-sig").write("D\n")
        open(os.path.join(cx, ".active-account"), "w").write("A")
        def cfg(u):
            json.dump({"lastKnownAccountUuid": u}, open(os.path.join(ad, "Claude", "config.json"), "w"))
        cfg("u-1")
        assert app_seat(ar, ad) == "A"
        cfg("u-2")
        assert app_seat(ar, ad) == "B"                                                       # found in meta.txt
        cfg("u-nope")
        assert app_seat(ar, ad) == "C"                                                       # unknown uuid: the folder's .active
        cfg("u-9")
        assert app_seat(ar, ad) == "C"                                                       # a dot folder is not a seat
        assert app_seat(ar, os.path.join(td, "none")) == "C" and app_seat(os.path.join(td, "none"), ad) is None
        cfg("u-2")
        assert in_use(cr, ar, ad, cx) == {"claude": {"cli": "D", "app": "B"}, "codex": {"app": "A"}}
        assert in_use(os.path.join(td, "x"), os.path.join(td, "x"), ad, os.path.join(td, "x")) == {"claude": {}, "codex": {}}
    ub = build([{"t": 5, "s": {"A": {"w": 0.1, "wr": 9, "ts": 5}, "B": {"w": 0.2, "wr": 9, "ts": 5}}, "codex": {"A": {"w": 0.1, "wr": 9, "wp": WEEK, "ts": 5}}}], 6, {}, False,
               {"inUse": {"claude": {"cli": "B", "app": "B"}, "codex": {"app": "A", "cli": "Z"}}})["providers"]
    assert [a["badges"] for a in ub[0]["accounts"]] == [[], ["CLI", "App"]] and ub[0]["inUse"] == {"cli": "B", "app": "B"} and [a["badges"] for a in ub[1]["accounts"]] == [["App"]] and ub[1]["inUse"] == {"app": "A"}
    ub = build([{"t": 5, "s": {"A": {"w": 0.1, "wr": 9, "ts": 5}}}], 6, {}, False, {"inUse": {"claude": {"cli": "Q"}}})["providers"][0]
    assert ub["accounts"][0]["badges"] == [] and "inUse" not in ub                          # a seat the provider does not list shows nothing

    # Host guard
    assert host_ok("127.0.0.1:8787", 8787) and host_ok("localhost:8787", 8787)
    assert not host_ok("evil.example:8787", 8787) and not host_ok("127.0.0.1:8788", 8787)
    assert not host_ok("127.0.0.1", 8787) and not host_ok(None, 8787) and not host_ok("127.0.0.1:8787.evil.com", 8787)

    # backfill: every line type, a reset boundary, the 5-minute dedupe, idempotence
    L = 1_800_000_000
    wr = L + 3 * 86400                           # A's weekly reset grid: wr - k * 7 days
    latest = {"A": {"w": 0.5, "wr": wr, "f": 0.1, "fr": wr}, "B": {"w": 0.2, "wr": wr + 7200}, "F": {"w": 0.3, "wr": wr}}

    def ts(t):
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))
    log = "\n".join([
        ts(L - 9 * 86400) + "  ROTATED 'F' -> A (a@x.org) session 0%, weekly 41%, fable 14%",                  # before the window
        ts(L - 5 * 86400) + "  NO USABLE TARGET - staying on 'C'. B=s0%/w80% (capped)",                         # B w .8, resets at L-4d+2h
        ts(L - 4 * 86400) + "  ROTATED 'F' -> A (a@x.org) session 0%, weekly 41%, fable 14%",                  # A w .41 f .14
        ts(L - 4 * 86400 + 100) + "  TRIGGER: active account 'A' FABLE window CAPPED at 100% (Gate C cannot run) [via StopFailure]",  # within 5 min
        ts(L - 3 * 86400) + "  NO USABLE TARGET - staying on 'C'. A=s0%/w77% F=s0%/w99% Z=s0%/w5% C=s100%/w61% E=s102%/w34% (note)",
        ts(L - 2 * 86400) + "  TRIGGER: active account 'B' WEEKLY window CAPPED at 100% (session 20%) [via proxy]",
        ts(L - 2 * 86400 + 600) + "  TRIGGER: active account 'F' session at 83% burning 0.4%/min -> 85% by the next probe, bar 85% (weekly 78%, left to burn)",
        ts(L - 86400) + "  TRIGGER: active account 'B' at 49% (session 49%, weekly 49%) >= 1%",
        ts(L - 86400 + 5) + "  TRIGGER: active account 'F' SESSION window CAPPED at 100% (weekly 61%) [via StopFailure]",
        ts(L - 86000) + "  DRY RUN: would rotate 'B' -> E (b@x.org) worst 0%, fable 0%",
        ts(L - 85000) + "  DRY RUN: would rotate 'F' -> B (new-b@x.org) worst 0%, fable 0%",
        ts(L - 80000) + "  something else entirely",
    ])
    recs, em = backfill_records(log, latest, L - 8 * 86400, L)
    assert em == {"A": "a@x.org", "B": "new-b@x.org"}, em                  # newest email per label, only labels we know
    assert all(r.get("b") == 1 and all("s" not in s for s in r["s"].values()) for r in recs)
    ts_ = [r["t"] for r in recs]
    assert ts_ == sorted(ts_) and all(b - a >= 300 for a, b in zip(ts_, ts_[1:])), ts_   # 5-minute dedupe
    assert recs[0]["t"] == int(L - 5 * 86400) and recs[0]["s"] == {"B": {"w": 0.8, "wr": wr + 7200 - 7 * 86400}}, recs[0]
    first = recs[1]["s"]
    assert first["A"] == {"w": 0.41, "wr": wr, "f": 1.0, "fr": wr}, first          # the capped f (100 s later) folded in
    assert first["B"]["w"] == 0.8 and "F" not in first
    nut = next(r for r in recs if r["t"] == int(L - 3 * 86400))
    assert nut["s"]["A"]["w"] == 0.77 and nut["s"]["F"]["w"] == 0.99 and "Z" not in nut["s"]
    assert nut["s"]["A"]["f"] == 1.0                                          # carried: no reset before wr
    assert nut["s"]["B"] == {"w": 0.0, "wr": wr + 7200}, nut["s"]["B"]        # carried across B's reset grid line => 0
    wk = next(r for r in recs if r["t"] == int(L - 2 * 86400))
    assert wk["s"]["B"]["w"] == 1.0                                           # WEEKLY capped
    assert wk["s"]["A"]["w"] == 0.77                                          # carried forward (same grid week)
    last = recs[-1]["s"]
    assert last["F"]["w"] == 0.61 and last["B"]["w"] == 0.49, last        # (weekly N%) and the "at 49%" forms
    # idempotent: dropping the old "b" records and re-merging gives the same list
    real = [{"t": L, "s": latest}]
    merged = sorted(real + recs, key=lambda h: h["t"])
    again = sorted([h for h in merged if not h.get("b")] + backfill_records(log, latest, L - 8 * 86400, L)[0], key=lambda h: h["t"])
    assert again == merged
    # seat labels are letters of any length: every pattern of the log reads a multi-letter label (and still a one-letter one)
    assert LOG_EMAIL.search("ROTATED 'Personal' -> Work (w@x.org) session 0%").groups() == ("Work", "w@x.org") and LOG_EMAIL.search("-> B (b@x.org)").group(1) == "B"
    assert parse_log_line("ROTATED 'Personal' -> Work (w@x.org) session 0%, weekly 41%, fable 14%") == {"Work": {"w": 0.41, "f": 0.14}}
    assert parse_log_line("ROTATED 'F' -> Work (w@x.org) session 0%, weekly 41%") == {"Work": {"w": 0.41}} and parse_log_line("ROTATED 'Personal' -> A (a@x.org) session 0%, weekly 7%") == {"A": {"w": 0.07}}
    assert parse_log_line("NO USABLE TARGET - staying on 'Work'. Personal=s0%/w80% Work=s1%/w60% C=s0%/w5% (capped)") == {"Personal": {"w": 0.8}, "Work": {"w": 0.6}, "C": {"w": 0.05}}
    # a seat whose session usage is unknown (the rotator prints n/a) still yields its weekly reading; an unknown weekly yields nothing
    assert parse_log_line("NO USABLE TARGET - staying on 'Work'. A=sn/a/w10% (capped (cached cap in force)) B=sn/a/wn/a (capped (cached cap in force)) C=s5%/w20%") == {"A": {"w": 0.1}, "C": {"w": 0.2}}
    assert parse_log_line("TRIGGER: active account 'Personal' WEEKLY window CAPPED at 100% (session 20%) [via proxy]") == {"Personal": {"w": 1.0}}
    assert parse_log_line("TRIGGER: active account 'Work' at 49% (session 49%, weekly 49%) >= 1%") == {"Work": {"w": 0.49}}
    assert parse_log_line("TRIGGER: active account 'A' FABLE window REJECTED by the server (claim seven_day_overage_included; Gate C cannot run)") == {}
    assert parse_log_line("TRIGGER: active account 'A' FABLE window REJECTED by the server (claim seven_day_overage_included; weekly 62%; Gate C cannot run)") == {"A": {"w": 0.62}}
    assert parse_log_line("TRIGGER: active account 'A' FABLE window REJECTED by the server (claim seven_day_overage_included; fable 20%; weekly 62%; Gate C cannot run)") == {"A": {"f": 0.2, "w": 0.62}}
    mlog = "\n".join([ts(L - 4 * 86400) + "  ROTATED 'Personal' -> Work (w@x.org) session 0%, weekly 41%, fable 14%",
                      ts(L - 3 * 86400) + "  DRY RUN: would rotate 'Work' -> Personal (p@x.org) worst 0%, fable 0%"])
    mrecs, mem = backfill_records(mlog, {"Work": {"w": 0.5, "wr": wr}, "Personal": {"w": 0.2, "wr": wr}}, L - 8 * 86400, L)
    assert mem == {"Work": "w@x.org", "Personal": "p@x.org"} and mrecs and mrecs[0]["s"]["Work"]["w"] == 0.41, (mem, mrecs)

    # 3: typical-day profile and the backtest, on two synthetic weeks (local midnight start) that use 1 %/h of one account in local hours 9-16 only
    base, u, syn = time.mktime((2026, 1, 5, 0, 0, 0, 0, 0, -1)), 0.0, []
    for k in range(14 * 288):
        t = int(base + k * 300)
        u = 0.0 if k % 2016 == 0 else u + (0.01 / 12 if 9 <= time.localtime(t - 300).tm_hour < 17 else 0)
        syn.append({"t": t, "s": {"A": {"w": u, "wr": base + (k // 2016 + 1) * WEEK, "ts": t}}})
    prof, typ = hour_profile(syn, "w")
    assert all(abs(prof[h] - 1.0) < 0.05 for h in range(9, 17)) and all(prof[h] < 0.05 for h in list(range(9)) + list(range(17, 24))), prof
    assert abs(typ - 8 / 24) < 0.02 and hour_profile(syn[:200], "w") is None                 # under 24 h of history: no profile
    assert hour_profile([syn[0], dict(syn[0], t=syn[0]["t"] + 30 * 3600)], "w") is None         # a step longer than a day cannot be placed
    sl = build(syn, syn[-1]["t"], {}, False)["providers"][0]["limits"][0]
    assert len(sl["profile"]) == 24 and sl["typical"] == round(typ, 2) and "profile" not in build(syn[:200], syn[199]["t"], {}, False)["providers"][0]["limits"][0]
    mid = base
    two = lambda: [{"used": 0, "reset": mid + 30 * DAY, "period": WEEK}] * 2
    flat, only0 = project(two(), 50, mid, 5 * 3600), project(two(), [100] + [0] * 23, mid, 5 * 3600)         # twins of the node test cases
    assert flat[1] == mid + 14400 and project(two(), [50] * 24, mid, 5 * 3600) == flat and only0[1] is None and dict(only0[0])[mid + 3600] == 100.0 and only0[0][-1][1] == 100.0
    assert project(two(), [100, 50] + [0] * 22, mid, 7200)[0][-1] == (mid + 7200, 50.0)
    t0, pf = time.mktime((2026, 1, 5, 12, 59, 0, 0, 0, -1)), [0] * 24            # twin of the node case: a step across a local-hour boundary takes each part's own hour rate
    pf[12] = 60
    assert project([{"used": 0.95, "reset": t0 + 600, "period": WEEK}], pf, t0, 3600)[1] is None          # 1 % used by the 13:09 reset, not a run-out at 13:04
    pj = project([{"used": 0.95, "reset": t0 + 30 * DAY, "period": WEEK}], pf, t0, 1200)
    assert pj[1] is None and dict(pj[0])[t0 + 600] == 4.0 and project([{"used": 0.95, "reset": t0 + 30 * DAY, "period": WEEK}], 60, t0, 1200)[1] == t0 + 300      # a scalar rate is unaffected
    bt = backtest(syn, (("claude", "w", "x"),))["x"]
    assert bt["n"] >= 40 and bt["typical"] < 1 and bt["typical"] * 5 < min(bt["3h"], bt["24h"]), bt          # the profile follows the day, a flat burn cannot
    bt3 = backtest([dict(h, s={lab: h["s"]["A"] for lab in "ABC"}) for h in syn], (("claude", "w", "x"),))["x"]     # three identical seats: the pool is 3x, its % is not
    assert bt3["n"] == bt["n"] and all(abs(bt3[m] / bt[m] - 1) < 0.25 for m in BT_METHODS), {m: (bt[m], bt3[m]) for m in BT_METHODS}      # same scale (unnormalized: about 3x); not identical, since project() spreads a pooled drain over three seats
    table, best = backtest_table({"x": bt})
    assert best == "typical" and "lowest overall: typical" in table and backtest_table({})[1] is None

    # build: 15-minute downsample, generic windows, drain
    now = L + 5 * 3600
    hist = []
    for i in range(0, 6 * 3600, 300):           # a record every 5 min, 6 hours, claude A used 0.01 more each step
        hist.append({"t": L + i, "s": {"A": {"w": 0.01 * (i // 300) / 10, "wr": L + 90000, "ts": L + i}},
                     "grok": {"grok": {"w": 0.2, "wr": L + 40000, "wp": 604800, "ts": L}}})
    hist[3]["b"] = 1
    blob = build(hist, now, {"claude": {"A": "a@x.org"}}, True)
    assert [p["id"] for p in blob["providers"]] == ["claude", "grok"] and blob["app"] is True and blob["first"] == L
    cl, gk = blob["providers"]
    assert cl["accounts"][0]["email"] == "a@x.org" and cl["total"] == cl["loaded"] == 1
    lim = next(x for x in cl["limits"] if x["id"] == "w")
    assert [x["id"] for x in cl["limits"]] == ["w"] and lim["cap"] == 100       # no Fable data -> no f limit
    stamps = [p[0] for p in lim["hist"]]
    assert all(b - a >= 1 for a, b in zip(stamps, stamps[1:])) and len({t // 900 for t in stamps}) == len(stamps)
    assert len(lim["hist"]) == 24 and lim["hist"][0][2] == 0
    assert lim["hist"][1][0] == L + 1500 and lim["hist"][1][2] == 0            # last record of bucket 0 is t=L+600
    bf = next(p for p in lim["hist"] if p[0] // 900 == (L + 900) // 900)
    assert bf[2] == 0                                                          # hist[3] was the first of its bucket, not the last
    assert abs(lim["burn"]["1"] - 1.2) < 0.06 and lim["burn"]["24"] is not None
    dr = lim["drain"]["1"]
    assert dr and all(b[0] - a[0] == 3600 for a, b in zip(dr, dr[1:])) and dr[-1][0] == now, dr[-2:]
    assert lim["seats"] == [{"used": 0.01 * 71 / 10, "reset": L + 90000, "period": WEEK}], lim["seats"]
    assert gk["limits"][0]["label"] == "Weekly credits" and gk["limits"][0]["burn"]["1"] == 0.0
    assert gk["accounts"][0]["windows"][0]["reset"] == L + 40000
    assert gk["name"] == "xAI" and gk["note"] == PROVIDER_NOTE["grok"] and "note" not in cl
    # a window whose reset passed counts as 0 used and its reset rolls forward
    stale = build([{"t": L, "s": {"A": {"w": 0.9, "wr": L - 10, "ts": L - 99}}}], L, {}, False)["providers"][0]
    assert stale["limits"][0]["now"] == 100.0 and stale["accounts"][0]["windows"][0] == {"id": "w", "label": "Weekly", "used": 0.0, "reset": L - 10 + WEEK, "assumed": True}
    fresh = build([{"t": L, "s": {"A": {"w": 0.9, "wr": L + 10, "ts": L - 99}, "B": {"w": 0.3, "wr": L - 10, "ts": L - 5}}}], L, {}, False)["providers"][0]["accounts"]
    assert "assumed" not in fresh[0]["windows"][0] and "assumed" not in fresh[1]["windows"][0]      # reset still ahead / read after the reset: a real value
    # 6: the API status per window travels with the seat into the blob, and not past the window's reset
    sa = build([{"t": L, "s": {"A": {"w": 0.9, "wr": L + 10, "ts": L - 5, "wt": "allowed_warning", "st": "rejected", "ft": None}, "B": {"w": 0.3, "wr": L - 10, "ts": L - 99, "wt": "rejected"}}}], L, {}, False)["providers"][0]["accounts"]
    assert sa[0]["windows"][0]["stat"] == "allowed_warning" and "stat" not in sa[1]["windows"][0]
    # a Fable reset that passed after Fable's own (older) read is assumed, even though the session/weekly row was read after it
    fz = build([{"t": L, "s": {"A": {"w": 0.3, "wr": L + 10, "ts": L - 5, "f": 0.9, "fr": L - 60, "fts": L - 3 * 86400}}}], L, {}, False)["providers"][0]["accounts"][0]["windows"]
    assert [x.get("assumed") for x in fz if x["id"] == "f"] == [True], fz
    # a Fable value read days before the seat's session/weekly row carries its own readAt; a seat without fts (or the other windows) gets none
    fa = build([{"t": L, "s": {"A": {"w": 0.9, "wr": L + 10, "ts": L - 5, "f": 0.2, "fr": L + 10, "fts": L - 5 * 86400}, "B": {"w": 0.3, "wr": L + 10, "ts": L - 5, "f": 0.1, "fr": L + 10}}}], L, {}, False)["providers"][0]["accounts"]
    assert fa[0]["readAt"] == L - 5 and [w.get("readAt") for w in fa[0]["windows"]] == [None, L - 5 * 86400] and all("readAt" not in w for w in fa[1]["windows"]), fa
    keep_root, rd = ROOT, tempfile.mkdtemp()
    try:
        globals()["ROOT"] = rd
        os.makedirs(os.path.join(rd, "A"))
        for fn, ts_, dd in (("usage-cache.json", 100, {"s5_util": .1, "s5_reset": 9, "w7_util": .5, "w7_reset": 9, "s5_stat": "allowed", "w7_stat": "allowed_warning", "oi7_stat": None}),
                            ("usage-cache-fable.json", 90, {"oi7_util": .2, "oi7_reset": 9, "oi7_stat": "rejected", "s5_stat": "x", "w7_stat": "y"})):
            json.dump({"ts": ts_, "data": dict(dd, ok=True, access="ok")}, open(os.path.join(rd, "A", fn), "w"))
        rs_ = read_seat("A")
        assert (rs_["st"], rs_["wt"], rs_["ft"], rs_["f"]) == ("allowed", "allowed_warning", "rejected", 0.2), rs_      # s/w from the newest read that measured them, Fable's from the one that carries it
        assert rs_["ts"] == 100 and rs_["fts"] == 90, rs_             # Fable's own read time is its cache's (older than the Haiku one), not the seat's
        for fts_ in (110, 100):     # a newer (or same-second) headerless Fable error leaves the Haiku reading in place
            json.dump({"ts": fts_, "data": {"ok": True, "access": "ok", "http": 500, "note": "http 500: api_error: Overloaded"}}, open(os.path.join(rd, "A", "usage-cache-fable.json"), "w"))
            rs_ = read_seat("A")
            assert (rs_["ts"], rs_["s"], rs_["w"], rs_["st"]) == (100, .1, .5, "allowed"), rs_
            assert rs_["f"] is None and "fts" not in rs_, rs_             # no Fable measurement at all: no Fable read time either
        fable_path = os.path.join(rd, "A", "usage-cache-fable.json")
        fable_cap = {"ts": 110, "data": {"ok": True, "src": "proxy", "http": 429,
                     "oi7_stat": "rejected", "oi7_util": None, "oi7_reset": "120"}}
        with open(fable_path, "w", encoding="utf-8") as fh:
            json.dump(fable_cap, fh)
        rs_ = read_seat("A")
        assert (rs_["ts"], rs_["s"], rs_["w"]) == (100, .1, .5), rs_
        def check_cap(seat):
            def account(at):
                return build([{"t": 110, "s": {"A": seat}}], at, {}, False)["providers"][0]["accounts"][0]
            assert account(110)["statusCaps"] == [{"stat": "rejected", "reset": 120}], account(110)
            assert "statusCaps" not in account(120)
        check_cap(rs_)
        assert rs_["f"] is None and "fts" not in rs_, rs_                 # status alone supplies no Fable utilization sample
        with open(fable_path, "w", encoding="utf-8") as fh:
            json.dump({"ts": 90, "data": {"ok": True, "oi7_util": .2, "oi7_reset": 105, "oi7_stat": "allowed"},
                       "fable_cap": fable_cap}, fh)
        rs_ = read_seat("A")
        assert (rs_["f"], rs_["fts"], rs_["fr"]) == (.2, 90, 105), rs_
        assert rs_["ft"] == "rejected", rs_
        check_cap(rs_)
    finally:
        globals()["ROOT"] = keep_root
        __import__("shutil").rmtree(rd, ignore_errors=True)
    assert stale["limits"][0]["burn"] == {"1": None, "3": None, "6": None, "24": None} and stale["limits"][0]["drain"]["1"] == []
    assert build([], L)["providers"] == [] and build([], L)["first"] is None
    # F: seat weights (seatWeights, then planWeights by the detected plan, then 1) and Codex plan detection from the rollout logs
    def tk(t, used, reset, inp, cached, out, plan="team"):
        return json.dumps({"timestamp": iso(t), "type": "event_msg", "payload": {"type": "token_count",
                           "info": {"total_token_usage": {"input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out}},
                           "rate_limits": {"limit_id": "codex", "plan_type": plan, "primary": {"used_percent": used, "window_minutes": 10080, "resets_at": reset}, "secondary": None}}})
    WA, WB = N + 400_000, N + 500_000
    with tempfile.TemporaryDirectory() as td:
        for lab in "AB":
            os.makedirs(os.path.join(td, "homes", lab))
        roll(os.path.join(td, "homes", "A", "sessions", "rollout-a.jsonl"), [tk(N - 5000, 10, WA, 100, 0, 0, "team")], N - 100)
        roll(os.path.join(td, "homes", "B", "sessions", "rollout-b.jsonl"), [tk(N - 4000, 40, WB, 100, 0, 0, "pro")], N - 100)
        roll(os.path.join(td, "sessions", "rollout-act.jsonl"), [tk(N - 3000, 11, WA + 30, 1, 0, 0, "team"), tk(N - 2000, 3, N + 777, 1, 0, 0, "ghost")], N - 100)
        plans = codex_measure(td, N)[0]
        assert plans == {"A": "team", "B": "pro"}, plans       # the active-login event is A's by its reset; the one matching nobody is skipped
        cfgp = os.path.join(td, "cfg.json")
        json.dump({"seatWeights": {"codex": {"B": 5, "X": -1, "Y": "5", "Z": True}, "claude": {"A": 0.5}}, "planWeights": {"codex": {"Pro": 3, "team": 1}}, "junk": 1}, open(cfgp, "w"))
        c = read_weights_cfg(cfgp)
        assert c == {"seat": {"codex": {"B": 5.0}, "claude": {"A": 0.5}}, "plan": {"codex": {"Pro": 3.0, "team": 1.0}}}, c      # negative, string and bool weights are dropped
        assert read_weights_cfg(os.path.join(td, "none.json")) == {"seat": {}, "plan": {}}
        set_weights(dict(c, plans={"codex": plans}))
        assert wt("codex", "B") == (5.0, "seatWeights") and wt("codex", "A") == (1.0, "plan team")      # a seat's own weight beats its plan's
        assert wt("claude", "A") == (0.5, "seatWeights") and wt("claude", "Z") == (1.0, None) and wt("grok", "q") == (1.0, None)
        assert wt("codex", "B") == (5.0, "seatWeights") and WCFG["plan"]["codex"]["Pro"] == 3.0
        set_weights(dict(c, seat={}, plans={"codex": plans}))
        assert wt("codex", "B") == (3.0, "plan pro")           # plan names match without regard to case
        ch = [{"t": N, "codex": {s: {"w": .2, "wr": N + 9999, "wp": WEEK, "ts": N} for s in "AB"}}]
        acc = build(ch, N, {}, False, {"weights": dict(c, seat={}, plans={"codex": plans})})["providers"][0]["accounts"]
        assert "w" not in acc[0] and acc[0]["plan"] == "team" and acc[1]["w"] == 3.0 and acc[1]["wsrc"] == "plan pro" and acc[1]["plan"] == "pro", acc
        set_weights({"seat": {}, "plan": {}, "plans": {"codex": {"A": "team", "B": "pro"}}})
        mp = build_provider([{"t": 1, "codex": {"A": {"ts": 1, "w": 0.1}, "B": {"ts": 1, "w": 0.1}}}], "codex", {}, 2, {})
        assert "different plans (pro, team)" in mp["note"], mp.get("note")
        assert "w" not in build(ch, N, {}, False, {})["providers"][0]["accounts"][1]       # no extra: weights reset to 1
    # G: the pool is weighted: a x5 seat B next to a regular seat A
    set_weights({"seat": {"claude": {"B": 5.0, "Z": 0.0}}})
    far = T + 30 * 86400
    assert remaining(rec(T, A=(0.5, far), B=(0.1, far)), "w") == (500.0, 2)         # (0.5 + 5 x 0.9) x 100 of a 600 cap
    assert remaining(rec(T, A=(0.5, far), B=(0.1, far), Z=(0.0, far)), "w") == (500.0, 2)      # weight 0 is left out
    hw = [rec(T, A=(0.1, far), B=(0.1, far)), rec(T + 3600, A=(0.2, far), B=(0.12, far))]
    assert abs(burn(hw, "w", 3, T + 3600) - 20) < 1e-9                                # A +10 % and B +2 % x 5, in weighted % per hour
    pw, ew = project([{"used": 0, "reset": far, "period": WEEK}, {"used": 0, "reset": far, "period": WEEK, "w": 5}], 100, T, 8 * 3600)
    assert dict(pw)[T] == 600 and dict(pw)[T + 3600] == 500 and ew == T + 6 * 3600, (ew, pw[:3])      # 100 %/h = one regular seat an hour
    pw, ew = project([{"used": 0, "reset": far, "period": WEEK}, {"used": 0, "reset": T + 1800, "period": WEEK, "w": 5}], 600, T, 3600)
    assert [dict(pw)[T + d] for d in (600, 1200, 1800, 2400)] == [500, 400, 600, 500]       # 600 %/h = a regular seat per 10 min, taken from the x5 seat (resets first), which refills at 1800
    assert project([{"used": 0.5, "reset": far, "period": WEEK, "w": 0}], 100, T, 600)[0][0][1] == 0.0      # a seat of weight 0 holds nothing
    assert project([{"used": 0.95, "reset": T + 600, "period": WEEK}], 60, T, 3600)[1] == T + 300           # twin of the node case: empty inside a step, before a reset
    assert project([{"used": 0.95, "reset": T + 120, "period": WEEK}], 60, T, 3600)[1] is None             # ... a reset first refills it: no run-out
    wl = build([rec(T, A=(0.5, far), B=(0.1, far), Z=(0.9, far))], T, {}, False, {"weights": {"seat": {"claude": {"B": 5.0, "Z": 0.0}}}})["providers"][0]
    lm = wl["limits"][0]
    assert lm["cap"] == 600 and lm["now"] == 500.0 and [s.get("w") for s in lm["seats"]] == [None, 5.0] and lm["hist"][0][1] == 500.0, lm      # Z is out of the pool
    assert [a.get("w") for a in wl["accounts"]] == [None, 5.0, 0.0] and wl["accounts"][1]["wsrc"] == "seatWeights"
    set_weights(None)
    # each history point carries the capacity of the seats it counted, so a seat added or removed later does not rescale the past: two half-used seats (100 of 200), then one removed
    # (50 of 100): the page reads 50 % for both, not 100 % for the first against today's cap of 100
    pc = build([rec(T, A=(0.5, far), B=(0.5, far)), rec(T + 3600, A=(0.5, far))], T + 3600, {}, False, {})["providers"][0]["limits"][0]
    assert pc["cap"] == 100 and [x[1:] for x in pc["hist"]] == [[100.0, 0, 200.0], [50.0, 0, 100.0]], pc["hist"]
    assert [round(x[1] * 100 / x[3]) for x in pc["hist"]] == [50, 50]
    assert pc["hist"][0][3] == 200.0 and wl["limits"][0]["hist"][0][3] == 600.0            # (the weighted pool above: 1 + 5 seats)
    set_weights(None)
    # H: measured ratio of a Codex seat's capacity: uncached tokens per 1 % of weekly use over the last 21 days, against the weight-1 seats
    def steps(t0, start, n, per, reset):
        """An anchor event, then n whole-percent ticks each preceded by a half-way event at the old percent; `per` = (input, cached, output) tokens added per percent."""
        ev, used, tot = [tk(t0, start, reset, 0, 0, 0)], start, [0, 0, 0]
        for i in range(n):
            for half, u in ((1, used), (2, used + 1)):
                tot = [tot[0] + per[0] / 2, tot[1] + per[1] / 2, tot[2] + per[2] / 2]
                ev.append(tk(t0 + 1200 * i + 600 * half, u, reset, int(tot[0]), int(tot[1]), int(tot[2])))
            used += 1
        return ev
    with tempfile.TemporaryDirectory() as td:
        for lab in "ABCD":
            os.makedirs(os.path.join(td, "homes", lab))
        # per percent, uncached = input - cached + output: A 1500 - 700 + 200 = 1000 tokens, B 6000 - 2500 + 1500 = 5000, C 1000 but only 3 percents
        roll(os.path.join(td, "homes", "A", "sessions", "rollout-a.jsonl"), steps(N - 80_000, 10, 8, (1500, 700, 200), WA)
             + steps(N - 40 * 86400 + 100, 10, 8, (10_000_000, 0, 0), WA - 30 * 86400), N - 100)       # old pairs (a different window, 40 days back) are not counted
        roll(os.path.join(td, "homes", "B", "sessions", "rollout-b.jsonl"), steps(N - 80_000, 40, 8, (6000, 2500, 1500), WB), N - 100)
        roll(os.path.join(td, "homes", "C", "sessions", "rollout-c.jsonl"), steps(N - 80_000, 5, 3, (1500, 700, 200), WB + 100_000), N - 100)
        plans, pairs = codex_measure(td, N)
        assert len(pairs["A"]) == 8 + 8 and len(pairs["B"]) == 8 and len(pairs["C"]) == 3 and "D" not in pairs, {k: len(v) for k, v in pairs.items()}     # ticks, not adjacent events
        assert sorted(round(v) for t, v in pairs["B"]) == [5000] * 8 and sorted(round(v) for t, v in pairs["C"]) == [1000] * 3, pairs["B"]
        set_weights({"seat": {"codex": {"B": 5.0}}})
        m = measured_ratios(pairs, N)
        assert m == {"A": (1.0, 8, {}), "B": (5.0, 8, {}), "C": (None, 3, {})}, m      # 5 pairs needed; A's 40-day-old pairs left out; B over the weight-1 seat A
        set_weights(None)
        m = measured_ratios(pairs, N)           # every seat weight 1: the reference is the smallest of them (A, 1000)
        assert m["B"][0] == 5.0 and m["A"][0] == 1.0, m
        assert measured_ratios({"A": [(N, 1000.0)] * 4}, N) == {"A": (None, 4, {})} and measured_ratios({}, N) == {}
        # a seat with fewer than 5 pairs in 21 days falls back to all its pairs and says how old they are; fewer than 5 altogether: still no ratio
        old = lambda n, v, d: [(N - d * DAY + i, float(v)) for i in range(n)]
        mw = measured_ratios({"A": old(8, 1000, 1), "B": old(6, 3000, 30) + old(2, 9000, 2), "C": old(4, 3000, 30), "D": old(3, 3000, 2) + old(2, 3000, 30)}, N)
        assert mw["A"] == (1.0, 8, {}) and mw["B"] == (3.0, 8, {"wide": True, "from": N - 30 * DAY, "to": N - 2 * DAY + 1}), mw      # B: 2 in the window, so all 8 (median 3000); reference = A, the smallest (1000)
        assert mw["C"] == (None, 4, {}) and mw["D"] == (3.0, 5, {"wide": True, "from": N - 30 * DAY, "to": N - 2 * DAY + 2}), mw
        assert weight_suggestions({"A": old(8, 1000, 1), "B": old(24, 3000, 30)}, N) == {}      # the suggestion stays strict: only the last 21 days
        # a token counter that goes back (a new session) and a window change start a fresh anchor; a tick with no tokens in it is skipped
        e = lambda t, u, r, k: (t, None, u, r, k)
        assert token_pairs([e(1, 10, 99, 100), e(2, 11, 99, 50), e(3, 12, 99, 250), e(4, 13, 99, 250), e(5, 14, 99 + 5000, 900), e(6, 15, 99 + 5000, 1900)]) == [(3, 200.0), (6, 1000.0)]
        # one active-login log that goes A -> B -> A -> (an event of no seat) -> A: its token counter is cumulative over the whole session, so each seat's pairs
        # are measured within a run of consecutive events of that seat, never across another seat's (or an unattributable event's) tokens
        kn = {WA: {"A"}, WB: {"B"}}
        ea, eb, eg = (lambda t, u, k: (t, None, u, WA + 30, k)), (lambda t, u, k: (t, None, u, WB + 30, k)), (lambda t, u, k: (t, None, u, N + 777, k))
        runs = seat_runs([ea(1, 10, 1000), ea(2, 11, 2000), eb(3, 40, 102000), ea(4, 12, 104000), eg(5, 3, 500000), ea(6, 13, 600000), (7, None, None, None, 1)], kn)
        assert [(s, [e[0] for e in r]) for s, r in runs] == [("A", [1, 2]), ("B", [3]), ("A", [4]), ("A", [6])], runs      # B, none, and a reset-less event each end a run; the unattributable one is in none
        assert seat_runs([ea(1, 10, 1), ea(2, 11, 2)], {WA: {"A", "X"}}) == [] and seat_runs([ea(1, 10, 1)], {WA: {"A"}, WA + 60: {"B"}}) == []      # two seats within SLOP: unattributable
        with tempfile.TemporaryDirectory() as td2:
            for lab in "AB":
                os.makedirs(os.path.join(td2, "homes", lab))
            roll(os.path.join(td2, "homes", "A", "sessions", "rollout-a.jsonl"), [tk(N - 9000, 5, WA, 1, 0, 0)], N - 100)
            roll(os.path.join(td2, "homes", "B", "sessions", "rollout-b.jsonl"), [tk(N - 9000, 30, WB, 1, 0, 0)], N - 100)
            ev = [(10, WA + 30, 1000), (11, WA + 30, 2000),                  # A: 1 % for 1000 tokens
                  (40, WB + 30, 102000), (41, WB + 30, 103000),              # B takes the session's counter up by 100000 and ticks 1 % for 1000
                  (12, WA + 30, 104000), (13, WA + 30, 105000),              # A again: a new run, so 104000 is not measured against A's 2000
                  (3, N + 777, 500000),                                      # an event that matches no seat's window
                  (14, WA + 30, 600000), (15, WA + 30, 601000)]              # A again: another new run, not measured against 105000
            roll(os.path.join(td2, "sessions", "rollout-act.jsonl"), [tk(N - 8000 + 100 * i, u, r, k, 0, 0) for i, (u, r, k) in enumerate(ev)], N - 100)
            _, p2 = codex_measure(td2, N)
            assert [round(v) for _, v in p2["A"]] == [1000, 1000, 1000] and [round(v) for _, v in p2["B"]] == [1000], p2      # not 102000 / 495000 spanning the other seat's tokens
        blob = build([{"t": N, "codex": {s: {"w": .2, "wr": N + 9999, "wp": WEEK, "ts": N} for s in "ABCD"}}], N, {}, False,
                     {"weights": {"seat": {"codex": {"B": 5.0}}}, "codex": {"pairs": pairs}})["providers"][0]["accounts"]
        assert [a["ratio"] for a in blob] == [{"n": 8, "x": 1.0}, {"n": 8, "x": 5.0}, {"n": 3}, {"n": 0}], [a["ratio"] for a in blob]
        assert "ratio" not in build([{"t": N, "s": {"A": {"w": .2, "wr": N + 9999}}}], N, {}, False, {})["providers"][0]["accounts"][0]       # Codex only
        wb = build([{"t": N, "codex": {s: {"w": .2, "wr": N + 9999, "wp": WEEK, "ts": N} for s in "AB"}}], N, {}, False, {"codex": {"pairs": {"A": old(8, 1000, 1), "B": old(6, 3000, 30)}}})["providers"][0]["accounts"]
        assert wb[1]["ratio"] == {"n": 6, "x": 3.0, "wide": True, "from": N - 30 * DAY, "to": N - 30 * DAY + 5}, wb[1]["ratio"]      # the fallback reaches the page
        # J0: one weekly meter per seat, but several Codex logs of that seat running at once: each log sees only its own share of the tokens between two ticks, so the
        # tokens per 1 % are the COMBINED tokens of all the seat's logs, not each log's share. Every percent here costs 500 tokens in log 1 and 500 in log 2.
        with tempfile.TemporaryDirectory() as td3:
            os.makedirs(os.path.join(td3, "homes", "A"))
            l1, l2 = [], []
            for i in range(7):
                l1.append(tk(N - 90_000 + 1000 * i, 10 + max(i - 1, 0), WA, 500 * i, 0, 0))       # log 1 reads the meter before log 2's tokens of this step have ticked it
                l2.append(tk(N - 90_000 + 1000 * i + 500, 10 + i, WA, 500 * i, 0, 0))
            roll(os.path.join(td3, "homes", "A", "sessions", "rollout-1.jsonl"), l1, N - 100)
            roll(os.path.join(td3, "homes", "A", "sessions", "rollout-2.jsonl"), l2, N - 100)
            pc = codex_measure(td3, N)[1]["A"]
            assert [round(v) for _, v in pc] == [1000] * 6, pc          # 1000 = 500 + 500; per log alone it would read 500 (or 1000 for the log that happens to tick, with the other's share missing)
            # an event of a window older than the newest is a lagging log, not a new window; the meter reading is the running maximum
            lag = merged_events([[(1, None, 10, WA, 0), (3, None, 11, WA, 500)], [(2, None, 12, WA + 30, 0), (4, None, 11, WA, 100), (5, None, 3, WA - 400_000, 50)]])
            assert [(t, u, k) for t, _, u, _, k in lag] == [(1, 10, 0), (2, 12, 0), (3, 12, 500), (4, 12, 600)], lag      # (5: a window from the past, dropped)
            # J0b: the seat moved from plan "team" to "pro": only the pro samples count, whatever the team ones were
            os.makedirs(os.path.join(td3, "homes", "B"))
            eb = [tk(N - 90_000 + 1000 * i, 10 + i, WB, 100_000 * i, 0, 0, "team") for i in range(7)] + [tk(N - 80_000 + 1000 * i, 20 + i, WB, 700_000 + 1000 * i, 0, 0, "pro") for i in range(7)]
            roll(os.path.join(td3, "homes", "B", "sessions", "rollout-b.jsonl"), eb, N - 100)
            plans3, pairs3 = codex_measure(td3, N)
            assert plans3["B"] == "pro" and [round(v) for _, v in pairs3["B"]] == [1000] * 6, pairs3["B"]      # not 100000 from the team samples
        set_weights(None)
    # I: a suggested weight for a Codex seat, from the same pairs: at least 20 samples, steady older and newer halves, more than 30 % off the weight, rounded
    def at(*vals):
        """(t, tokens per 1 %) samples an hour apart, the last one now."""
        return [(N - (len(vals) - 1 - i) * 3600, float(v)) for i, v in enumerate(vals)]
    refs = {"A": at(*[1000] * 8), "C": at(*[1000] * 8)}
    sug = lambda b, w=None: (set_weights({"seat": {"codex": {"B": w}}} if w is not None else None), weight_suggestions(dict(refs, B=b), N))[1]
    assert sug(at(*[3000] * 24)) == {"B": (3, 24)}                                           # qualifies: x3, steady
    assert sug(at(*[3000] * 19)) == {} and sug(at(*[3000] * 20)) == {"B": (3, 20)}          # 20 samples are enough, 19 are not
    assert sug(at(*[2000] * 12 + [4000] * 12)) == {} and sug(at(*[4000] * 12 + [2000] * 12)) == {}      # unsteady: the halves are 2x apart, whichever way
    assert sug(at(*[2800] * 12 + [3500] * 12)) == {"B": (3, 24)}                             # halves 1.25 apart: still steady
    assert sug(at(*[2800] * 12 + [3600] * 12)) == {}                                         # 1.29 apart: not
    assert sug(at(*[1250] * 24)) == {} and sug(at(*[1350] * 24)) == {"B": (1.5, 24)}        # within 30 % of the weight 1: nothing; beyond it: 1.35 -> 1.5
    assert sug(at(*[760] * 24)) == {}                                                        # 1 / 0.76 is off, but the nearest 0.5 is the weight itself
    assert sug(at(*[5200] * 24), 5.0) == {} and sug(at(*[3000] * 24), 5.0) == {"B": (3, 24)}    # against a configured weight
    assert sug(at(*[3000] * 24), 0.0) == {}                                                  # weight 0: left out, nothing to suggest
    assert sug(at(*[3000] * 24)) != {} and weight_suggestions({"B": at(*[3000] * 24)}, N) == {}      # no weight-1 seat to measure against
    assert sug([(t - 30 * 86400, v) for t, v in at(*[3000] * 24)]) == {}                     # older than 21 days: not counted
    assert [nice_weight(x) for x in (0.2, 0.74, 0.76, 1.3, 2.74, 2.76, 2.9, 3.4, 3.5, 4.5, 11.6)] == [0.5, 0.5, 1.0, 1.5, 2.5, 3, 3, 3, 4, 5, 12]
    bl = build([{"t": N, "codex": {s: {"w": .2, "wr": N + 9999, "wp": WEEK, "ts": N} for s in "ABC"}}], N, {}, False,
               {"codex": {"pairs": dict(refs, B=at(*[3000] * 24))}})["providers"][0]["accounts"]
    assert [a.get("suggest") for a in bl] == [None, {"w": 3, "n": 24}, None] and type(bl[1]["suggest"]["w"]) is int, bl
    set_weights(None)
    # the page keeps both placeholders from being re-scanned and escapes </
    assert "</" not in json.dumps({"x": "</script>"}, separators=(",", ":")).replace("</", "<\\/")
    # J: Claude reset credits (read-only): the parser, the version, the per-seat 6-hourly schedule (one seat per tick, 429 and sign-in holds, the kill switch). No network: fetch is injected.
    JN, ISO = 1_800_000_000, lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
    gr = lambda i, left=1, **k: dict({"id": i, "resets_left": left, "usable_now": True}, **k)
    blk = {"eligible": True, "grants": [gr("g1", 2, gives_back_weekly=True, ends_at=ISO(JN + 3 * DAY)), gr("g2", 1, type="full", ends_at=ISO(JN + 5 * DAY)),
                                         gr("g3", 4, type="full", paused=True), gr("g4", 1, type="full", ends_at=ISO(JN - 5)), gr("BAD id", 1), gr("g6", -1), gr("g7", 1.5),
                                         gr("g8", 0, type="weekly"), gr("g9", 1, type="session"), gr("g10", 1, clears=["five_hour"]), gr("g11", 1, clears=["weekly", "five_hour"]),
                                         gr("g12", 1, type="x"), gr("g13", 1, usable_now=False), gr("g14", 1, ends_at="soon"), gr("g15", True), "junk", None, gr("x" * 41, 1)],
           "next_grant_id": "g1"}
    pc_ = parse_cedar(blk, JN)
    assert pc_["eligible"] and [(g["id"], g["kind"], g["left"]) for g in pc_["grants"]] == [("g1", "fable", 2), ("g2", "full", 1), ("g8", "weekly", 0), ("g9", "session", 1),
                                                                                           ("g10", "session", 1), ("g11", "full", 1), ("g12", "other", 1)], pc_
    assert pc_["grants"][0]["endsAt"] == JN + 3 * DAY and pc_["grants"][3]["endsAt"] is None
    assert parse_cedar(None, JN) == parse_cedar({"eligible": False, "grants": [gr("a")]}, JN) == {"eligible": False, "grants": []}
    assert parse_cedar({"eligible": True}, JN) == {"eligible": True, "grants": []} and parse_cedar({"eligible": True, "grants": "x"}, JN)["grants"] == []
    assert all(parse_cedar(x, JN) is None for x in ("junk", 5, [], {}, {"eligible": "yes"}, {"grants": []}))
    assert parse_usage({"x": 1}, JN) == {"eligible": False, "grants": []} and parse_usage([1], JN) is None and parse_usage(None, JN) is None
    assert parse_usage({"cedar_ember": {"eligible": 1}}, JN) is None
    # the installed version: from `claude --version`, kept 6 h, a fallback when it will not run or says nothing usable
    class _R:
        def __init__(self, out):
            self.stdout = out
    vs = []
    nohome_ = os.path.join(tempfile.gettempdir(), "no-such-home-for-claude-version")      # the real ~/.local/bin/claude.exe must not decide these
    ok_run = lambda argv, **kw: (vs.append(argv), _R("2.1.400 (Claude Code)\n"))[1]
    _ver[:] = [0, ""]
    assert claude_version(JN, ok_run, lambda n: "C:/x/claude.exe", home=nohome_) == "2.1.400" and vs == [["C:/x/claude.exe", "--version"]]
    assert claude_version(JN + 60, ok_run, lambda n: "C:/x/claude.exe", home=nohome_) == "2.1.400" and len(vs) == 1        # kept, not re-read
    assert claude_version(JN + CREDITS_EVERY, lambda argv, **kw: _R("garbage"), lambda n: "c", home=nohome_) == CLI_FALLBACK

    def raising(argv, **kw):
        raise OSError("nope")
    assert claude_version(JN + 3 * CREDITS_EVERY, raising, lambda n: "c", home=nohome_) == CLI_FALLBACK and claude_version(JN + 6 * CREDITS_EVERY, ok_run, lambda n: None, home=nohome_) == CLI_FALLBACK
    # ~/.local/bin/claude.exe wins over the `claude` on PATH when it exists; PATH is the fallback when it does not
    hd_ = tempfile.mkdtemp()
    try:
        os.makedirs(os.path.join(hd_, ".local", "bin"))
        with open(os.path.join(hd_, ".local", "bin", "claude.exe"), "wb"):
            pass
        vs.clear()
        assert claude_version(JN + 9 * CREDITS_EVERY, ok_run, lambda n: "C:/path/claude.exe", hd_) == "2.1.400" and vs == [[os.path.join(hd_, ".local", "bin", "claude.exe"), "--version"]], vs
        vs.clear()
        assert claude_version(JN + 12 * CREDITS_EVERY, ok_run, lambda n: "C:/path/claude.exe", os.path.join(hd_, "none")) == "2.1.400" and vs == [["C:/path/claude.exe", "--version"]], vs
    finally:
        shutil.rmtree(hd_, ignore_errors=True)
    # run_bounded returns by its deadline: output and exit code of a plain child, TimeoutExpired for a hung one, and on Windows even when a grandchild
    # (an npm .cmd shim's node) keeps the pipe open after the child exited or after it was killed
    rb_ = run_bounded([sys.executable, "-c", "print('hi')"], 20, text=True, stdin=subprocess.DEVNULL)
    assert rb_.returncode == 0 and rb_.stdout == "hi" + os.linesep and rb_.stderr == "", rb_
    t0_ = time.monotonic()
    try:
        run_bounded([sys.executable, "-c", "import time; time.sleep(30)"], 2, stdin=subprocess.DEVNULL)
        assert False, "no timeout"
    except subprocess.TimeoutExpired:
        assert time.monotonic() - t0_ < 10, time.monotonic() - t0_
    if os.name == "nt":
        bd_ = tempfile.mkdtemp()
        try:
            crlf_ = chr(13) + chr(10)
            for nm_, body_ in (("held", "echo 1.2.3" + crlf_ + "start /b ping -n 30 127.0.0.1 >nul" + crlf_), ("hung", "ping -n 30 127.0.0.1 >nul" + crlf_)):
                with open(os.path.join(bd_, nm_ + ".cmd"), "wb") as fh_:
                    fh_.write(("@echo off" + crlf_ + body_).encode())
            t0_ = time.monotonic()
            rb_ = run_bounded([os.path.join(bd_, "held.cmd")], 3, text=True, stdin=subprocess.DEVNULL, creationflags=CHILD_FLAGS)
            bound_ = 3 + 16 + 5          # the documented worst case (timeout + ~16 s of kill and grace) plus a margin for an Idle-priority run
            assert rb_.returncode == 0 and rb_.stdout.strip() == "1.2.3" and time.monotonic() - t0_ < bound_, (rb_, time.monotonic() - t0_)     # child done, pipe still held
            t0_ = time.monotonic()
            try:
                run_bounded([os.path.join(bd_, "hung.cmd")], 3, stdin=subprocess.DEVNULL, creationflags=CHILD_FLAGS)
                assert False, "no timeout"
            except subprocess.TimeoutExpired:
                assert time.monotonic() - t0_ < bound_, time.monotonic() - t0_
        finally:
            shutil.rmtree(bd_, ignore_errors=True)
    _ver[:] = [JN + 99 * CREDITS_EVERY, "2.1.400"]                                        # pinned: the schedule below must not run the real `claude --version`
    # the schedule, against a temp seat root and provider cache
    keep_root, keep_pc, jd = ROOT, PCACHE, tempfile.mkdtemp()
    try:
        globals()["ROOT"], globals()["PCACHE"] = jd, os.path.join(jd, "p.json")
        for lab_ in "ABC":
            os.makedirs(os.path.join(jd, lab_))
            open(os.path.join(jd, lab_, "token.txt"), "w").write("secret-" + lab_)
        os.makedirs(os.path.join(jd, "D"))                                                   # no token file: never read
        calls = []

        def fake(plan):
            def f(req):
                calls.append((req.full_url, req.get_header("Authorization"), req.get_header("User-agent"), req.get_header("Anthropic-beta"), req.get_method()))
                return plan.get(req.get_header("Authorization")[7:].split("secret-")[1], (200, {"cedar_ember": blk}))
            return f
        st = Store.__new__(Store)
        st.lock = threading.RLock()
        plan = {"B": (429, None), "C": (401, None)}
        fx = fake(plan)
        r1 = st.credits_tick(JN, fx, "no-such-config.json")
        assert r1 == ("A", "ok") and len(calls) == 1 and calls[0][0] == CREDITS_URL and calls[0][4] == "GET"             # one seat per tick
        assert calls[0][1] == "Bearer secret-A" and calls[0][2].startswith("claude-cli/") and calls[0][2].endswith(" (external, cli)") and calls[0][3] == "oauth-2025-04-20"
        assert st.credits_tick(JN + 300, fx, "no-such-config.json") == ("B", "rl") and st.credits_tick(JN + 600, fx, "no-such-config.json") == ("C", "auth")
        assert st.credits_tick(JN + 900, fx, "no-such-config.json") is None and len(calls) == 3          # D has no token; A, B, C are not due for 6 h
        cc = load_pcache()["credits"]
        assert cc["A"]["eligible"] is True and cc["A"]["ts"] == JN and [g["id"] for g in cc["A"]["grants"]][:2] == ["g1", "g2"] and cc["A"]["next"] == JN + CREDITS_EVERY
        assert cc["B"]["note"] == "rate limited" and cc["B"]["hold"] == JN + 300 + CREDITS_EVERY and "ts" not in cc["B"] and cc["C"]["note"] == "sign-in needed"
        assert "secret-" not in open(PCACHE).read()                                                      # the token is never stored
        assert st.credits_read("B", JN + CREDITS_EVERY, fx, force=True) is None and len(calls) == 3      # a forced read still honours a 429 hold
        assert st.credits_tick(JN + CREDITS_EVERY - 1, fx, "no-such-config.json") is None
        plan.clear()
        assert st.credits_tick(JN + CREDITS_EVERY, fx, "no-such-config.json") == ("A", "ok") and len(calls) == 4      # A is due again; B (held to +300) and C follow in order
        assert st.credits_tick(JN + CREDITS_EVERY + 300, fx, "no-such-config.json") == ("B", "ok") and "hold" not in load_pcache()["credits"]["B"] and "note" not in load_pcache()["credits"]["B"]
        bad = fake({"A": (500, None), "B": (200, {"cedar_ember": "junk"}), "C": (0, "URLError")})
        before = load_pcache()["credits"]["A"]["grants"]
        assert st.credits_read("A", JN + 2 * CREDITS_EVERY, bad) == "fail" and load_pcache()["credits"]["A"]["grants"] == before     # any other failure keeps the last good reading
        assert st.credits_read("B", JN + 2 * CREDITS_EVERY + 1000, bad) == "fail" and st.credits_read("C", JN + 2 * CREDITS_EVERY + 1000, bad) == "fail"
        assert st.credits_read("A", JN + 2 * CREDITS_EVERY + 5, bad) is None                             # failures count as the 6-hourly attempt too
        assert st.credits_read("A", JN + 3 * CREDITS_EVERY, lambda req: 1 / 0) == "fail"                  # a raising fetch is a failed read, not a crash
        # a setup-token's 403 "scope requirement user:profile" is its own note, held a week; the seat's full app login is used when it has one
        sc = fake({"A": (403, {"type": "error", "error": {"type": "permission_error", "message": "OAuth token does not meet scope requirement user:profile"}}),
                   "B": (403, {"type": "error", "error": {"type": "permission_error", "message": "Request not allowed"}})})
        assert st.credits_read("A", JN + 4 * CREDITS_EVERY, sc, force=True, login=lambda l: (None, None)) == "scope"
        ea = load_pcache()["credits"]["A"]
        assert ea["note"] == "Reset credits need a full Claude login (not a setup-token)" and ea["hold"] == JN + 4 * CREDITS_EVERY + 7 * DAY
        assert not {"ts", "eligible", "grants", "nextId"} & set(ea)         # the reading from before the refusal is gone
        with pcache_txn() as c_:                                            # an entry stored before this rule: the next failed read drops its old reading too
            c_["credits"]["S"] = {"ts": JN, "eligible": True, "grants": before, "nextId": "g", "note": NOTE_SCOPE, "hold": JN + 1}
        assert st.credits_read("S", JN + 4 * CREDITS_EVERY, fake({"S": (429, {})}), force=True, login=lambda l: ("ok", "secret-S")) == "rl"
        with pcache_txn() as c_:
            es_ = c_["credits"].pop("S")
        assert es_["note"] == "rate limited" and not {"ts", "eligible", "grants", "nextId"} & set(es_), es_
        assert st.credits_read("A", JN + 4 * CREDITS_EVERY + CREDITS_EVERY + 1, sc, force=True, login=lambda l: (None, None)) is None      # not asked again for a week
        assert st.credits_read("B", JN + 4 * CREDITS_EVERY, sc, force=True, login=lambda l: (None, None)) == "auth"                         # another 403 is still sign-in needed
        # the scope hold lapses when the seat's credentials change (a captured app login, a rewritten token.txt): the seat is asked again at once
        keep_as_, snap_ = APP_SEATS, load_pcache()["credits"]["A"]
        tok_ = os.path.join(jd, "A", "token.txt")
        tok_st_ = os.stat(tok_)
        globals()["APP_SEATS"] = os.path.join(jd, "sig-app-seats")
        try:
            t_sig_, nc_ = JN + 5 * CREDITS_EVERY + 5, len(calls)
            assert st.credits_read("A", t_sig_, sc, login=lambda l: (None, None)) is None and len(calls) == nc_                 # unchanged credentials: still held
            assert st.credits_tick(t_sig_, sc, "no-such-config.json", labels=["A"]) is None and len(calls) == nc_
            os.makedirs(os.path.join(APP_SEATS, "A"))
            open(os.path.join(APP_SEATS, "A", "config.json"), "w").write("{}")                                               # the seat's full app login is captured
            assert st.credits_read("A", t_sig_, sc, login=lambda l: (None, None)) == "scope" and len(calls) == nc_ + 1       # asked again, whatever is left of `next` and of the hold
            assert st.credits_read("A", t_sig_ + 1, sc, login=lambda l: (None, None)) is None and len(calls) == nc_ + 1       # the new refusal is held against the new credentials
            assert load_pcache()["credits"]["A"]["hold"] == t_sig_ + 7 * DAY and "secret-" not in open(PCACHE).read()
            os.utime(tok_, ns=(tok_st_.st_atime_ns, tok_st_.st_mtime_ns + 5_000_000_000))                                    # token.txt rewritten
            assert st.credits_tick(t_sig_ + 2, sc, "no-such-config.json", labels=["A"]) == ("A", "scope") and len(calls) == nc_ + 2   # due straight away
            assert st.credits_tick(t_sig_ + 3, sc, "no-such-config.json", labels=["A"]) is None and len(calls) == nc_ + 2
            open(os.path.join(APP_SEATS, "A", "owner-uuid.txt"), "w").write("u")                                              # a capture writes this last
            assert st.credits_tick(t_sig_ + 4, sc, "no-such-config.json", labels=["A"]) == ("A", "scope") and len(calls) == nc_ + 3   # the completed login lifts it again
        finally:
            globals()["APP_SEATS"] = keep_as_
            os.utime(tok_, ns=(tok_st_.st_atime_ns, tok_st_.st_mtime_ns))
            save_pcache(dict(load_pcache(), credits=dict(load_pcache()["credits"], A=snap_)))
        n_ = len(calls)
        assert st.credits_read("C", JN + 4 * CREDITS_EVERY, fx, force=True, login=lambda l: ("ok", "secret-appC")) == "ok" and calls[-1][1] == "Bearer secret-appC"
        assert st.credits_read("C", JN + 5 * CREDITS_EVERY, fx, force=True, login=lambda l: ("expired", None)) == "expired" and len(calls) == n_ + 1
        assert load_pcache()["credits"]["C"]["note"] == "app login expired; open the app on this seat to refresh" and "secret-app" not in open(PCACHE).read()
        # a read started before a later forced re-read (say right after a reset) is stale when it answers: dropped, the newer reading stays
        gate_, res_ = threading.Event(), []

        def slow_(req):
            gate_.wait(5)
            return 200, {"cedar_ember": {"eligible": False}}
        th_ = threading.Thread(target=lambda: res_.append(st.credits_read("A", JN + 40 * CREDITS_EVERY, slow_, force=True, login=lambda l: (None, None))))
        th_.start()
        time.sleep(0.3)
        assert st.credits_read("A", JN + 40 * CREDITS_EVERY + 1, fx, force=True, login=lambda l: (None, None)) == "ok"
        gate_.set()
        th_.join(10)
        assert res_ == ["stale"] and load_pcache()["credits"]["A"]["eligible"] is True, (res_, load_pcache()["credits"]["A"])
        # app_login: only the same account's saved app login, through the read-only helper; anything odd is no login
        keep_as = APP_SEATS
        globals()["APP_SEATS"] = os.path.join(jd, "app-seats")
        try:
            for lab_, meta in (("A", "captured=1 account=a@x.example uuid=u label=A"), ("B", "captured=1 account=(no email) uuid=u label=B"), ("C", "captured=1 account=other@x.example")):
                os.makedirs(os.path.join(APP_SEATS, lab_))
                open(os.path.join(APP_SEATS, lab_, "config.json"), "w").write("{}")
                open(os.path.join(APP_SEATS, lab_, "meta.txt"), "w").write(meta + chr(10))
            open(os.path.join(APP_SEATS, "B", "email.txt"), "w").write("B@X.example")
            for lab_ in "ABC":
                open(os.path.join(jd, lab_, "email.txt"), "w").write(lab_.lower() + "@x.example")
                open(os.path.join(APP_SEATS, lab_, "owner-uuid.txt"), "w").write("acct-" + lab_)
            ORG_ = "0f0e0d0c-0b0a-4908-8706-050403020100"
            for lab_ in "AB":
                open(os.path.join(jd, lab_, "usage-cache.json"), "w").write(json.dumps({"ts": 1, "data": {"ok": True, "org": ORG_}}))
            runs = []

            class R_:
                def __init__(self, out):
                    self.stdout = out

            def hp_(out):
                def r(argv, **kw):
                    runs.append((argv, kw))
                    return R_(out)
                return r
            ok_ = lambda acct, org=ORG_: hp_(json.dumps({"state": "ok", "token": "tok-app", "expiresAt": 1, "accountUuid": acct, "orgUuid": org}).encode())
            okr = ok_("acct-A")
            os.makedirs(os.path.join(APP_SEATS, "E"))
            os.makedirs(os.path.join(jd, "E"))
            for fn_, txt_ in (("config.json", "{}"), ("meta.txt", "captured=1 account=e@x.example" + chr(10)), ("owner-uuid.txt", "acct-E")):
                open(os.path.join(APP_SEATS, "E", fn_), "w").write(txt_)
            open(os.path.join(jd, "E", "email.txt"), "w").write("e@x.example")
            open(os.path.join(jd, "E", "token.txt"), "w").write("secret-E")                  # a setup-token, which cannot read credits
            if os.name == "nt":
                # an app login that is this account's, with the seat's organization not recorded yet (no usage-cache): pending, never the setup-token
                # ... and the helper is not even run for it: nothing is decrypted that cannot be used (whatever it would have said, the answer is pending)
                assert app_login("E", ok_("acct-E")) == ("pending", None) and app_login("E", ok_("acct-B")) == ("pending", None) and app_login("E", hp_(b"junk")) == ("pending", None)
                assert app_login("E", hp_(b'{"state":"expired","expiresAt":1}')) == ("pending", None) and not runs
                os.remove(os.path.join(APP_SEATS, "E", "owner-uuid.txt"))
                assert app_login("E", ok_("acct-E")) == (None, None) and not runs                    # no owner file: cannot be tied to the seat, never decrypted either
                open(os.path.join(APP_SEATS, "E", "owner-uuid.txt"), "w").write("acct-E")
                assert app_login("A", okr) == ("ok", "tok-app") and app_login("B", ok_("acct-B")) == ("ok", "tok-app")     # email from meta.txt, or email.txt
                assert runs[0][0][-5:] == ["-Seat", "A", "-Org", ORG_, "-KeepPriority"] and runs[0][0][-6].endswith("app-login-token.ps1") and runs[0][1]["creationflags"] == CHILD_FLAGS
                assert app_login("C", okr) == (None, None) and app_login("D", okr) == (None, None) and len(runs) == 2      # another account's login, or none: never asked
                assert app_login("A", hp_(b'{"state":"expired","expiresAt":1}')) == ("expired", None)
                # the login is this seat's (owner and organization known): a helper that could not tell is a failed read, never "no login" (which falls back to token.txt)
                def raises_(exc):
                    def r(argv, **kw):
                        runs.append((argv, kw))
                        raise exc
                    return r
                for bad_h_ in (hp_(b"junk"), hp_(b""), hp_(b'{"state":"ok","token":""}'), hp_(b'{"state":"surprise"}'), hp_(b"[1]"),
                               raises_(subprocess.TimeoutExpired("pwsh", 60)), raises_(OSError("no pwsh")), raises_(subprocess.SubprocessError("x"))):
                    assert app_login("A", bad_h_) == ("fail", None), bad_h_
                assert app_login("A", hp_(b'{"state":"unreadable","why":"app login unreadable"}')) == ("unreadable", None)     # persistent: its own state, so it can be told to the user
                assert app_login("A", hp_(b'{"state":"none","why":"no user:profile login for this account"}')) == (None, None)     # a real "no login": the setup-token is tried as before
                assert app_login("A", ok_("acct-B")) == (None, None)                                  # the helper's account is not this seat's owner
                assert app_login("A", ok_("acct-A", "11111111-2222-4333-8444-555555555555")) == ("org", None)     # another organization than the seat's: never used, no setup-token either
                assert app_login("A", hp_(b'{"state":"org","why":"x"}')) == ("org", None)           # the helper found no entry for the seat's organization
                assert app_login("A", hp_(b'{"state":"ok","token":"tok-app","expiresAt":1}')) == (None, None)    # no identity at all
                os.remove(os.path.join(APP_SEATS, "A", "owner-uuid.txt"))
                assert app_login("A", okr) == (None, None)                                            # an unpinned seat
                open(os.path.join(APP_SEATS, "A", "owner-uuid.txt"), "w").write("acct-A")
                assert seat_token("A", lambda l: (None, None)) == ("secret-A", None) and seat_token("A", lambda l: ("expired", None)) == (None, "expired")
                assert seat_token("A", lambda l: ("fail", None)) == (None, "fail")              # not the setup-token
                r_ = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-File", os.path.join(HERE, "app-login-token.ps1"), "-SelfTest"], stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=120, creationflags=CHILD_FLAGS)
                assert r_.returncode == 0 and b"app-login-token selftest: ok" in r_.stdout, r_.stdout[-400:]
                for switch_, priority_ in (("-KeepPriority", b"BelowNormal"), ("", b"Idle")):
                    cmd_ = ("$ErrorActionPreference = 'Stop'; (Get-Process -Id $PID).PriorityClass = 'BelowNormal'; "
                            "& ./app-login-token.ps1 -Seat Z %s | Out-Null; (Get-Process -Id $PID).PriorityClass.ToString()" % switch_)
                    r_ = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", cmd_], cwd=HERE, env=dict(os.environ, USERPROFILE=jd, APPDATA=jd),
                                        stdin=subprocess.DEVNULL, capture_output=True, timeout=60, creationflags=CHILD_FLAGS)
                    assert r_.returncode == 0 and r_.stdout.strip() == priority_, r_
        finally:
            globals()["APP_SEATS"] = keep_as
        # a seat with an app login but no known organization: the credit read sends nothing (no setup-token fallback), sets no hold, a short retry and a
        # note, and works once the organization is recorded (the next read after that clears the note)
        pend_ = lambda l: ("pending", None)
        assert seat_token("E", pend_) == (None, "pending") and read_credits("E", JN, lambda req: 1 / 0, None, pend_) == ("pending", None)
        n_ = len(calls)
        assert st.credits_read("E", JN + 60 * CREDITS_EVERY, fx, force=True, login=pend_) == "pending" and len(calls) == n_
        ee_ = load_pcache()["credits"]["E"]
        assert "hold" not in ee_ and ee_["note"] == NOTE_PENDING and ee_["next"] == JN + 60 * CREDITS_EVERY + CREDITS_PENDING_RETRY < JN + 60 * CREDITS_EVERY + CREDITS_EVERY, ee_
        assert st.credits_read("E", JN + 60 * CREDITS_EVERY + 1, fx, login=pend_) is None and len(calls) == n_                  # not asked again before the short retry
        assert st.credits_read("E", JN + 60 * CREDITS_EVERY + CREDITS_PENDING_RETRY, fx, login=pend_) == "pending"                      # ... but due again after it
        # a seat that stays pending (reads 1, 2, 3 above, now a 4th and a 5th in a row) is asked every 15 min only for the first CREDITS_PENDING_TRIES - 1 reads, then every 6 h
        t_ = JN + 60 * CREDITS_EVERY + CREDITS_PENDING_RETRY
        bad_ = lambda req: 1 / 0                                                        # a fetch that fails: the read's state is "fail"
        assert load_pcache()["credits"]["E"]["pend"] == 2 and load_pcache()["credits"]["E"]["next"] == t_ + CREDITS_PENDING_RETRY
        assert st.credits_read("E", t_ + CREDITS_PENDING_RETRY, fx, login=pend_) == "pending" and load_pcache()["credits"]["E"]["pend"] == 3
        assert load_pcache()["credits"]["E"]["next"] == t_ + 2 * CREDITS_PENDING_RETRY
        assert st.credits_read("E", t_ + 2 * CREDITS_PENDING_RETRY, fx, login=pend_) == "pending"
        ee_ = load_pcache()["credits"]["E"]
        assert ee_["pend"] == 4 and ee_["next"] == t_ + 2 * CREDITS_PENDING_RETRY + CREDITS_EVERY and ee_["note"] == NOTE_PENDING, ee_      # the 4th in a row: back to 6 h
        # ... any other result ends the run: the counter is cleared, and a "fail" takes a pending note with it (a dropped, stale read touches nothing: see below)
        assert st.credits_read("E", t_ + 2 * CREDITS_PENDING_RETRY + 1, bad_, force=True, login=lambda l: ("ok", "t")) == "fail"
        ee_ = load_pcache()["credits"]["E"]
        assert "pend" not in ee_ and "note" not in ee_, ee_
        save_pcache(dict(load_pcache(), credits={"E": {"ts": 1, "note": NOTE_PENDING, "pend": 2}}))
        assert st.credits_read("E", t_ + 10 * CREDITS_EVERY, bad_, force=True, login=lambda l: ("ok", "t")) == "fail" and "note" not in load_pcache()["credits"]["E"]
        # an app login with no entry for the seat's organization ("org"): nothing is sent, no setup-token fallback, no hold, no short retry, its own note, cleared by the next other result
        org_ = lambda l: ("org", None)
        t2_ = t_ + 20 * CREDITS_EVERY
        n_ = len(calls)
        assert seat_token("E", org_) == (None, "org") and read_credits("E", JN, lambda req: 1 / 0, None, org_) == ("org", None)
        assert consume_reset("E", "full", "g1", "r1", lambda req: 1 / 0, None, org_)[0]["outcome"] == "error"
        save_pcache(dict(load_pcache(), credits={"E": {"ts": 1}}))
        assert st.credits_read("E", t2_, fx, force=True, login=org_) == "org" and len(calls) == n_
        ee_ = load_pcache()["credits"]["E"]
        assert ee_["note"] == NOTE_APP_ORG and "hold" not in ee_ and "pend" not in ee_ and ee_["next"] == t2_ + CREDITS_EVERY, ee_
        assert st.credits_read("E", t2_ + 1, bad_, force=True, login=lambda l: ("ok", "t")) == "fail" and "note" not in load_pcache()["credits"]["E"]
        # the helper gave no usable answer ("fail": a timeout, or its "busy"): nothing is sent, no setup-token fallback, no hold, no scope note, the ordinary interval; a pending/org note is cleared
        fail_ = lambda l: ("fail", None)
        assert seat_token("E", fail_) == (None, "fail") and read_credits("E", JN, lambda req: 1 / 0, None, fail_) == ("fail", None)
        res_f_ = consume_reset("E", "full", "g1", "r1", lambda req: 1 / 0, None, fail_)
        assert res_f_[0]["outcome"] == "error" and res_f_[1] is None and "could not be read" in res_f_[0]["text"]
        t4_ = t2_ + 25 * CREDITS_EVERY
        save_pcache(dict(load_pcache(), credits={"E": {"ts": 1, "note": NOTE_PENDING, "pend": 2}}))
        n_ = len(calls)
        assert st.credits_read("E", t4_, fx, force=True, login=fail_) == "fail" and len(calls) == n_
        ee_ = load_pcache()["credits"]["E"]
        assert "hold" not in ee_ and "pend" not in ee_ and "note" not in ee_ and ee_["next"] == t4_ + CREDITS_EVERY, ee_
        for attempt in (2, 3):
            st.credits_read("E", t4_ + attempt, fx, force=True, login=fail_)
            assert (load_pcache()["credits"]["E"].get("note") == NOTE_LOGIN_BUSY) == (attempt == 3)
        st.credits_read("E", t4_ + 4, bad_, force=True, login=lambda l: ("ok", "t"))
        assert "note" not in load_pcache()["credits"]["E"]
        # an app login the helper reported as read but not decryptable: its own note (not silent), nothing sent, no hold, no setup-token fallback; a later transient "fail" keeps the
        # note, an ok read clears it; a claim is refused naming it
        unr_ = lambda l: ("unreadable", None)
        assert seat_token("E", unr_) == (None, "unreadable") and read_credits("E", JN, lambda req: 1 / 0, None, unr_) == ("unreadable", None)
        t5_ = t4_ + 25 * CREDITS_EVERY
        save_pcache(dict(load_pcache(), credits={"E": {"ts": 1}}))
        n_ = len(calls)
        assert st.credits_read("E", t5_, fx, force=True, login=unr_) == "unreadable" and len(calls) == n_
        ee_ = load_pcache()["credits"]["E"]
        assert ee_["note"] == NOTE_APP_UNREADABLE and "hold" not in ee_ and ee_["next"] == t5_ + CREDITS_EVERY, ee_
        assert st.credits_read("E", t5_ + 1, bad_, force=True, login=fail_) == "fail" and load_pcache()["credits"]["E"]["note"] == NOTE_APP_UNREADABLE      # a transient fail keeps it
        assert st.credits_read("E", t5_ + 2, bad_, force=True, login=lambda l: ("ok", "t")) == "fail" and load_pcache()["credits"]["E"]["note"] == NOTE_APP_UNREADABLE
        assert st.credits_read("E", JN + 61 * CREDITS_EVERY, fx, force=True, login=lambda l: ("ok", "secret-appE")) == "ok" and "note" not in load_pcache()["credits"]["E"]       # an ok read clears it
        res_u_ = consume_reset("E", "full", "g1", "r1", lambda req: 1 / 0, None, unr_)
        assert res_u_[0]["outcome"] == "error" and res_u_[1] is None and NOTE_APP_UNREADABLE in res_u_[0]["text"]
        # a seat waiting for its organization (NOTE_PENDING) is read as soon as the organization is recorded, not when its back-off ends; a hold still holds it; without
        # the note a recorded organization changes nothing
        t3_, ucf_ = t2_ + 30 * CREDITS_EVERY, os.path.join(jd, "E", "usage-cache.json")
        tick_ = lambda n: st.credits_tick(n, fx, "no-such-config.json", labels=["E"])
        far_ = t3_ + 5 * 3600
        save_pcache(dict(load_pcache(), credits={"E": {"ts": 1, "note": NOTE_PENDING, "pend": 4, "next": far_}}))
        n_ = len(calls)
        assert tick_(t3_) is None and len(calls) == n_                                          # organization still unknown: the back-off stands
        open(ucf_, "w").write(json.dumps({"ts": 1, "data": {"ok": True, "org": ORG_}}))
        try:
            save_pcache(dict(load_pcache(), credits={"E": {"ts": 1, "note": NOTE_PENDING, "pend": 4, "next": far_, "hold": far_}}))
            assert tick_(t3_) is None and len(calls) == n_                                      # a hold is still respected
            save_pcache(dict(load_pcache(), credits={"E": {"ts": 1, "note": NOTE_PENDING, "pend": 4, "next": far_}}))
            assert tick_(t3_) == ("E", "ok") and len(calls) == n_ + 1 and calls[-1][1] == "Bearer secret-E"      # organization recorded: read now
            ee_ = load_pcache()["credits"]["E"]
            assert "note" not in ee_ and "pend" not in ee_ and ee_["next"] == t3_ + CREDITS_EVERY, ee_
            save_pcache(dict(load_pcache(), credits={"E": {"ts": 1, "next": far_}}))
            assert tick_(t3_ + 1) is None and len(calls) == n_ + 1                              # no pending note: the ordinary schedule
        finally:
            os.remove(ucf_)
        save_pcache(dict(load_pcache(), credits={"E": {"ts": 1, "note": NOTE_PENDING}}))
        def newer_(l):                                                                  # a later read of the seat starts while this one is in flight: this one is dropped
            with pcache_txn() as c_:
                c_["credits"]["E"]["gen"] = c_["credits"]["E"].get("gen", 0) + 1
            return ("ok", "t")
        assert st.credits_read("E", t_ + 11 * CREDITS_EVERY, bad_, force=True, login=newer_) == "stale" and load_pcache()["credits"]["E"]["note"] == NOTE_PENDING      # the entry belongs to the newer read: a pending note it set is not popped
        save_pcache(dict(load_pcache(), credits={"E": {"ts": 1, "note": "rate limited"}}))
        assert st.credits_read("E", t_ + 12 * CREDITS_EVERY, bad_, force=True, login=newer_) == "stale" and load_pcache()["credits"]["E"]["note"] == "rate limited"   # another note is left alone
        assert st.credits_read("E", JN + 60 * CREDITS_EVERY + 1, fx, force=True, login=lambda l: ("ok", "secret-appE")) == "ok" and calls[-1][1] == "Bearer secret-appE"
        assert "note" not in load_pcache()["credits"]["E"]                                                                     # a later ok read clears the note
        n_ = len(calls)
        off = os.path.join(jd, "off.json")
        open(off, "w").write('{"claudeResetCredits": false}')
        assert credits_enabled(off) is False and credits_enabled(os.path.join(jd, "none.json")) and credits_enabled(os.path.join(jd, "p.json"))
        assert st.credits_tick(JN + 9 * CREDITS_EVERY, fx, off) is None and len(calls) == n_              # the kill switch: no call at all
        # build: the grants become the banked column (a count, a muted line per grant); not eligible / no reading / expired show nothing
        ex = {"credits": {"A": {"ts": JN, "eligible": True, "grants": parse_cedar(blk, JN)["grants"]},
                          "B": {"ts": JN, "eligible": False, "grants": []}, "C": {"note": "sign-in needed"}}}
        ba_ = build([{"t": JN, "s": {k: {"w": 0.1, "wr": JN + 9, "ts": JN} for k in "ABCD"}}], JN + 10, {}, False, ex)["providers"][0]["accounts"]
        assert ba_[0]["banked"] == 7 and ba_[0]["bankedAt"] == JN and [(x["title"], x.get("n")) for x in ba_[0]["bankedList"]] == [
            ("Fable reset", 2), ("Full reset", None), ("5-hour reset", None), ("5-hour reset", None), ("Full reset", None), ("Reset", None)], ba_[0]
        assert ba_[0]["bankedList"][0]["expiresAt"] == JN + 3 * DAY and ba_[0]["bankedList"][-1]["expiresAt"] is None                 # no expiry sorts last
        assert "banked" not in ba_[1] and ba_[1]["bankedAt"] == JN and "bankedAt" not in ba_[2] and ba_[2]["bankedNote"] == "Sign-in needed" and "banked" not in ba_[3]
        # a login that cannot read credits at all (a setup-token) hides its older reading; a passing refusal keeps it
        old_ = dict(ex["credits"]["A"], nextId="g")
        for note_, kept_ in ((NOTE_SCOPE, False), ("rate limited", True)):
            a_ = build([{"t": JN, "s": {"A": {"w": 0.1, "wr": JN + 9, "ts": JN}}}], JN + 10, {}, False, {"credits": {"A": dict(old_, note=note_)}, "claudeReset": True})["providers"][0]["accounts"][0]
            assert ("banked" in a_, "bankedAt" in a_, bool(a_.get("bankedList"))) == (kept_,) * 3 and a_["bankedNote"] == cap_note(note_), a_
        # notes read as sentences on the page: a plain lowercase first word is capitalised (the stored text is not touched), a file name, code word or capital is left alone
        assert [cap_note(x) for x in ("no usable reading", "sign-in expired: run grok to sign in again", "rate limited", "Kimi isn't signed in", "muse_usage_for_dashboard.py is missing", "`muse` was not found", "", "5-hour limit")] == [
            "No usable reading", "Sign-in expired: run grok to sign in again", "Rate limited", "Kimi isn't signed in", "muse_usage_for_dashboard.py is missing", "`muse` was not found", "", "5-hour limit"]
        nc_ = build([{"t": 5, "s": {"A": {"ok": False, "note": "no usable reading"}}}], 9, {}, False, {})["providers"][0]["accounts"][0]
        assert nc_["note"] == "No usable reading", nc_

        gone = build([{"t": JN, "s": {"A": {"w": 0.1, "wr": JN + 9, "ts": JN}}}], JN + 4 * DAY, {}, False, ex)["providers"][0]["accounts"][0]       # the Fable grant (3 d) has expired by now
        assert gone["banked"] == 5 and gone["bankedList"][0]["title"] == "Full reset"
        assert "banked" not in build([{"t": JN, "s": {"A": {"w": 0.1, "wr": JN + 9, "ts": JN}}}], JN, {}, False, {})["providers"][0]["accounts"][0]
    finally:
        globals()["ROOT"], globals()["PCACHE"] = keep_root, keep_pc
        _ver[:] = [0, ""]
        __import__("shutil").rmtree(jd, ignore_errors=True)
    # K: Claude Apply reset - the grant the server picks, the claim (request id kept while unconfirmed), every outcome, the re-read after, and the HTTP guards.
    # No network: fetch is injected, and the handler runs on a spare loopback port against a fake store.
    import http.client
    from http.server import ThreadingHTTPServer
    KN = int(time.time())                                                                # Store.claude_reset reads the clock itself
    kblk = {"eligible": True, "next_grant_id": "g1", "grants": [gr("g1", 2, gives_back_weekly=True, ends_at=ISO(KN + 3 * DAY)), gr("g2", 1, type="full", ends_at=ISO(KN + 5 * DAY)),
            gr("g8", 0, type="weekly"), gr("g9", 1, type="session"), gr("g10", 1, clears=["five_hour"]), gr("g11", 1, clears=["weekly", "five_hour"]), gr("g12", 1, type="x"),
            gr("g13", 1, type="full", usable_now=False), gr("g3", 4, type="full", paused=True)]}
    kb = parse_cedar(kblk, KN)
    assert kb["nextId"] == "g1" and [g["usable"] for g in kb["grants"]][:2] == [True, True] and "nextId" not in parse_cedar(dict(kblk, next_grant_id="BAD id"), KN)
    assert parse_cedar(dict(kblk, grants=[gr("u1", 1, type="full", usable_now="yes")]), KN)["grants"][0]["usable"] is False        # only a real true is usable
    ke = dict(kb, ts=KN)
    assert [g["id"] for g in usable_grants(ke, "fable", KN)] == ["g1"] and [g["id"] for g in usable_grants(ke, "full", KN)] == ["g2", "g11"]   # soonest first, no expiry last
    assert [g["id"] for g in usable_grants(ke, "session", KN)] == ["g9", "g10"] and usable_grants(ke, "weekly", KN) == []                  # g8 has no resets left
    assert usable_grants(dict(ke, nextId="g3"), "full", KN) == [] and usable_grants({k: v for k, v in ke.items() if k != "nextId"}, "full", KN) == []   # T3's next-grant gate
    assert usable_grants(dict(ke, eligible=False), "fable", KN) == [] and usable_grants({}, "fable", KN) == []
    assert usable_grants(ke, "fable", KN + 3 * DAY) == []                                                                                 # expired by now
    kh = [{"t": KN, "s": {"A": {"w": 0.1, "wr": KN + 9, "ts": KN}, "B": {"w": 0.1, "wr": KN + 9, "ts": KN}}}]
    kx = {"credits": {"A": ke, "B": dict(ke, nextId=None)}, "claudeReset": True}
    kp = build(kh, KN + 10, {}, False, kx)["providers"][0]
    assert kp["canReset"] is True and kp["accounts"][0]["resets"] == [{"kind": "fable", "left": 2, "endsAt": KN + 3 * DAY}, {"kind": "full", "left": 2, "endsAt": KN + 5 * DAY},
                                                                      {"kind": "session", "left": 2, "endsAt": None}], kp["accounts"][0]
    assert "resets" not in build(kh, KN + 10, {}, False, dict(kx, credits={"A": dict(ke, note=NOTE_SCOPE)}))["providers"][0]["accounts"][0]      # a login that cannot read credits: no Apply from an older reading
    assert "resets" not in kp["accounts"][1] and kp["accounts"][1]["banked"] == 7                       # counted, but no Apply without the next grant
    assert "g1" not in json.dumps(kp)                                                                   # no grant id reaches the page
    # a kind with an unsettled claim is offered as a resend even when its credit is no longer listed
    assert pending_claims({"credits_claims": {"A:full": {"id": "r", "gid": "g2"}, "A:g9": {"id": "o"}, "B:fable": {"id": "x"}, "C:weekly": "junk"}}) == {"A:full": "r"}
    kq = build(kh, KN + 10, {}, False, dict(kx, claims={"A:full": "rA", "B:session": "rB"}))["providers"][0]
    assert kq["accounts"][0]["resets"][1] == {"kind": "full", "left": 2, "endsAt": KN + 5 * DAY, "pending": True, "rid": "rA"}, kq["accounts"][0]["resets"]
    assert kq["accounts"][1]["resets"] == [{"kind": "session", "pending": True, "rid": "rB"}] and "pending" not in kq["accounts"][0]["resets"][0]
    kp = build(kh, KN + 10, {}, False, dict(kx, claudeReset=False))["providers"][0]
    assert "canReset" not in kp and "resets" not in kp["accounts"][0] and kp["accounts"][0]["banked"] == 7                # switched off: the count stays, the buttons go
    keep = {k: globals()[k] for k in ("ROOT", "PCACHE", "APPLOG", "STATE", "credits_enabled")}
    kd = tempfile.mkdtemp()
    _ver[:] = [KN + DAY, "2.1.400"]                                                       # pinned: no real `claude --version`
    try:
        globals().update(ROOT=kd, PCACHE=os.path.join(kd, "p.json"), APPLOG=os.path.join(kd, "app.log"), STATE=kd)
        ORG = "0f0e0d0c-0b0a-4908-8706-050403020100"
        for lab_ in "AB":
            os.makedirs(os.path.join(kd, lab_))
            open(os.path.join(kd, lab_, "token.txt"), "w").write("secret-" + lab_)
        open(os.path.join(kd, "A", "usage-cache.json"), "w").write(json.dumps({"ts": KN, "data": {"ok": True, "org": ORG}}))
        open(os.path.join(kd, "B", "usage-cache.json"), "w").write(json.dumps({"ts": KN, "data": {"ok": True, "org": "not-a-uuid"}}))
        assert claude_org("A") == ORG and claude_org("B") == "" and claude_org("Z") == ""
        kc, post = [], [(200, {"result": "reset"})]

        def kf(req):
            kc.append((req.get_method(), req.full_url, req.data, req.get_header("Authorization"), req.get_header("Content-type"), req.get_header("Anthropic-beta"),
                       req.get_header("User-agent")))
            if req.get_method() == "GET":
                return 200, {"cedar_ember": dict(kblk, grants=[x for x in kblk["grants"] if not (isinstance(x, dict) and x.get("id") == "g1")])}   # g1 spent
            r_ = post.pop(0)
            if isinstance(r_, Exception):
                raise r_
            return r_
        ks = Store.__new__(Store)
        rr_ = []                                                                          # each live re-read of usage a reset asked for
        ks.lock, ks.rebuild, ks.reread_usage = threading.RLock(), lambda now: None, lambda: rr_.append(1)
        save_pcache({"credits": {"A": dict(ke), "B": dict(ke)}})
        ids = iter("rid%d" % i for i in range(1, 99))
        nid = lambda: next(ids)
        r_ = ks.claude_reset("A", "fable", kf, nid)
        assert r_ == {"outcome": "redeemed", "text": "Fable reset applied to seat A."}, r_
        assert rr_ == [1], rr_                                                            # a confirmed reset reads the usage again: the seat is no longer shown capped
        assert kc[0][:3] == ("POST", RESET_URL % ORG, b'{"program": "cedar_ember", "grant_id": "g1", "request_id": "rid1"}'), kc[0]
        assert RESET_URL % ORG == "https://api.anthropic.com/api/organizations/%s/reset_rate_limits" % ORG
        assert kc[0][3:6] == ("Bearer secret-A", "application/json", "oauth-2025-04-20") and kc[0][6].startswith("claude-cli/") and kc[0][6].endswith(" (external, cli)")
        assert kc[1][:2] == ("GET", CREDITS_URL) and len(kc) == 2                                           # the seat is read again straight after
        pc = load_pcache()
        assert pc["credits_claims"] == {} and [g["id"] for g in pc["credits"]["A"]["grants"]][0] == "g2" and usable_grants(pc["credits"]["A"], "fable", KN) == []
        assert "secret-" not in open(PCACHE).read() and "secret-" not in open(APPLOG).read() and "seat A fable -> redeemed" in open(APPLOG).read()
        # a confirmed reset spends its grant in the cache even when the follow-up read is refused by a hold: the page must not offer the spent grant
        # as a fresh Apply (a new request id for the same grant would be a second spend); the hold itself is not weakened
        hid_ = lambda it=iter("ridH%d" % i for i in range(9)): next(it)         # ids of their own: the checks below count on rid2, rid3
        hold_ = int(time.time()) + DAY
        save_pcache({"credits": {"A": dict(ke, hold=hold_)}})
        n_ = len(kc)
        post.append((200, {"result": "reset"}))
        g0_ = load_pcache()["credits"]["A"].get("gen") or 0
        assert ks.claude_reset("A", "fable", kf, hid_)["outcome"] == "redeemed" and len(kc) == n_ + 1 and kc[-1][0] == "POST"      # no GET: the hold refused it
        e_ = load_pcache()["credits"]["A"]
        assert e_.get("gen") == g0_ + 1, e_            # the confirmed spend makes a credit read already in flight stale (the held forced read bumps nothing)
        assert e_["hold"] == hold_ and [g["left"] for g in e_["grants"] if g["id"] == "g1"] == [1], e_
        assert build(kh, KN + 10, {}, False, dict(kx, credits={"A": e_}))["providers"][0]["accounts"][0]["resets"][0] == {"kind": "fable", "left": 1, "endsAt": KN + 3 * DAY}
        post.append((200, {"result": "reset"}))
        assert ks.claude_reset("A", "fable", kf, hid_)["outcome"] == "redeemed"                                                    # its last one
        e_ = load_pcache()["credits"]["A"]
        assert not any(g["id"] == "g1" for g in e_["grants"]) and usable_grants(e_, "fable", KN) == [] and load_pcache()["credits_claims"] == {}, e_
        assert not any(r["kind"] == "fable" for r in build(kh, KN + 10, {}, False, dict(kx, credits={"A": e_}))["providers"][0]["accounts"][0].get("resets", []))
        assert ks.claude_reset("A", "fable", kf, hid_)["outcome"] == "noCredit" and len(kc) == n_ + 2                              # no third claim goes out
        # an unconfirmed outcome spends nothing
        save_pcache({"credits": {"A": dict(ke, hold=hold_)}})
        post.append(TimeoutError("t"))
        ks.claude_reset("A", "fable", kf, hid_)
        assert [g["left"] for g in load_pcache()["credits"]["A"]["grants"] if g["id"] == "g1"] == [2] and (load_pcache()["credits"]["A"].get("gen") or 0) == (ke.get("gen") or 0)
        # spend_grant, an `alreadyRedeemed` answer (prev_send given): a reading taken more than SEND_SETTLE s after the claim's previous send is trusted
        # and left alone; one at (a tie) or before that, in particular one taken while that send was in flight, is decremented
        sgc_ = lambda **kw: {"credits": {"A": dict(ke, **kw)}}
        for ts_, spent_ in ((KN - 10, True), (KN - 1, True), (KN, True), (KN + 1, False), (KN + 100, False)):
            c_ = sgc_(ts=ts_)
            spend_grant(c_, "A", "g2", KN, KN - SEND_SETTLE)
            assert (not any(g["id"] == "g2" for g in c_["credits"]["A"]["grants"])) is spent_, (ts_, c_)
        c_ = sgc_(ts=KN - 10)
        spend_grant(c_, "A", "g2", KN)                                                               # a fresh `redeemed` (no prev_send) always decrements, whatever the reading's age
        assert not any(g["id"] == "g2" for g in c_["credits"]["A"]["grants"])
        # spend_grant, the next-grant gate: spending the grant the reading names as `nextId` down to 0 must not make every other kind unusable until the next read
        c_ = sgc_()
        spend_grant(c_, "A", "g1", KN)
        assert c_["credits"]["A"]["nextId"] == "g1" and [g["left"] for g in c_["credits"]["A"]["grants"] if g["id"] == "g1"] == [1]        # one left: still the next grant
        spend_grant(c_, "A", "g1", KN)
        assert not any(g["id"] == "g1" for g in c_["credits"]["A"]["grants"]) and c_["credits"]["A"]["nextId"] == "g2"                      # gone: the soonest usable one is next
        assert [g["id"] for g in usable_grants(c_["credits"]["A"], "full", KN)] == ["g2", "g11"] and [g["id"] for g in usable_grants(c_["credits"]["A"], "session", KN)] == ["g9", "g10"]
        c_ = sgc_(grants=[g for g in ke["grants"] if g["id"] == "g1"])
        spend_grant(c_, "A", "g1", KN), spend_grant(c_, "A", "g1", KN)
        assert c_["credits"]["A"]["grants"] == [] and "nextId" not in c_["credits"]["A"]                                                    # nothing left to be next
        c_ = sgc_()
        spend_grant(c_, "A", "g2", KN)
        assert c_["credits"]["A"]["nextId"] == "g1"                                                  # another grant's spend leaves the next grant alone
        # ... and through claude_reset (a hold keeps the follow-up read from replacing the grants): an alreadyRedeemed resend spends only an older reading
        for ts_, left_ in ((KN - 200, []), (KN - 100, []), (KN - 90, []), (KN - 100 + SEND_SETTLE, []), (KN - 100 + SEND_SETTLE + 1, [1]), (KN, [1])):      # a claim saved without sentAt falls back to `at`; KN-90 was taken in flight
            save_pcache({"credits": {"A": dict(ke, ts=ts_, hold=hold_)}, "credits_claims": {"A:full": {"id": "ridN", "gid": "g2", "at": KN - 100}}})
            post.append((200, {"result": "already_used"}))
            assert ks.claude_reset("A", "full", kf, hid_)["outcome"] == "alreadyRedeemed"
            assert [g["left"] for g in load_pcache()["credits"]["A"]["grants"] if g["id"] == "g2"] == left_, (ts_, load_pcache()["credits"]["A"]["grants"])
        # the lost first send: sent at KN-300 (never landed), a reading at KN-200 still lists the grant, the resend at KN-100 landed (its answer lost), the third send answers
        # already_used. `at` is still KN-300, so a rule on `at` would skip the decrement for the KN-200 reading, which predates the landing; one taken within SEND_SETTLE of the
        # KN-100 send may predate a slow landing, and is decremented too.
        for ts_, left_ in ((KN - 200, []), (KN - 100, []), (KN - 99, []), (KN - 100 + SEND_SETTLE, []), (KN - 100 + SEND_SETTLE + 1, [1])):
            save_pcache({"credits": {"A": dict(ke, ts=ts_, hold=hold_)}, "credits_claims": {"A:full": {"id": "ridLost", "gid": "g2", "at": KN - 300, "sentAt": KN - 100}}})
            post.append((200, {"result": "already_used"}))
            assert ks.claude_reset("A", "full", kf, hid_)["outcome"] == "alreadyRedeemed"
            assert [g["left"] for g in load_pcache()["credits"]["A"]["grants"] if g["id"] == "g2"] == left_, (ts_, load_pcache()["credits"]["A"]["grants"])
        # every send stamps sentAt before the POST: an unconfirmed first send and an unconfirmed resend each leave their own time on the claim
        save_pcache({"credits": {"A": dict(ke)}})
        post.append(TimeoutError("t"))
        t0_ = int(time.time())
        ks.claude_reset("A", "full", kf, hid_)
        cl_ = load_pcache()["credits_claims"]["A:full"]
        assert t0_ <= cl_["sentAt"] <= int(time.time()) and cl_["at"] <= cl_["sentAt"], cl_
        save_pcache(dict(load_pcache(), credits_claims={"A:full": dict(cl_, at=KN - 300, sentAt=KN - 200)}))
        post.append(TimeoutError("t"))
        ks.claude_reset("A", "full", kf, hid_)
        cl2_ = load_pcache()["credits_claims"]["A:full"]
        assert cl2_["at"] == KN - 300 and cl2_["sentAt"] >= t0_ and cl2_["id"] == cl_["id"], cl2_
        # the token and the version are resolved BEFORE the claim is stamped: a slow resolution (a helper run) must not push the POST past `sentAt`
        real_st_, real_cv_, done_ = globals()["seat_token"], globals()["claude_version"], []

        def slow_st_(label, login=app_login):
            time.sleep(1.1)
            done_.append(int(time.time()))              # the resolution ends here; the stamp must not be earlier
            return real_st_(label, login)
        save_pcache({"credits": {"A": dict(ke)}})
        post.append(TimeoutError("t"))
        globals()["seat_token"] = slow_st_
        try:
            ks.claude_reset("A", "full", kf, lambda: "ridSlow")
        finally:
            globals()["seat_token"] = real_st_
        assert done_ and load_pcache()["credits_claims"]["A:full"]["sentAt"] >= done_[0], (done_, load_pcache()["credits_claims"])
        # a seat whose token cannot be resolved sends nothing and stamps nothing: a new claim is not even saved, a pending one keeps its time
        for lg_, text_ in (((lambda l: ("fail", None)), "could not be read just now"), ((lambda l: ("expired", None)), NOTE_APP_EXPIRED), ((lambda l: ("pending", None)), "not signed in")):
            n_ = len(kc)
            save_pcache({"credits": {"A": dict(ke)}})
            r_ = ks.claude_reset("A", "full", kf, nid, login=lg_)
            assert r_["outcome"] == "error" and text_ in r_["text"] and [c[0] for c in kc[n_:]] == ["GET"] and not load_pcache().get("credits_claims"), (text_, r_, kc[n_:])
            save_pcache({"credits": {"A": dict(ke)}, "credits_claims": {"A:full": {"id": "ridKeep", "gid": "g2", "at": KN - 300, "sentAt": KN - 200}}})
            r_ = ks.claude_reset("A", "full", kf, nid, login=lg_)
            assert text_ in r_["text"] and load_pcache()["credits_claims"]["A:full"] == {"id": "ridKeep", "gid": "g2", "at": KN - 300, "sentAt": KN - 200}
            assert [c[0] for c in kc[n_:]] == ["GET", "GET"], kc[n_:]                           # no POST either time
        save_pcache({"credits": {"A": dict(ke)}})
        # a pending claim that never settles is cleared by hand (and only that seat and kind)
        save_pcache({"credits": {"A": dict(ke)}, "credits_claims": {"A:full": {"id": "ridP", "gid": "g2", "at": 1}, "A:fable": {"id": "ridF", "gid": "g1", "at": 1}}})
        assert ks.claude_reset_clear("A", "full", "ridOld") == {"outcome": "error", "text": "That pending reset changed; reload to see it."}      # not the claim the page showed
        assert sorted(load_pcache()["credits_claims"]) == ["A:fable", "A:full"] and load_pcache()["credits_claims"]["A:full"]["id"] == "ridP"       # ... so it is left alone
        assert ks.claude_reset_clear("A", "full", "ridP") == {"outcome": "ok", "text": "Cleared the pending full reset on seat A."}
        assert list(load_pcache()["credits_claims"]) == ["A:fable"] and "pending claim cleared by hand" in open(APPLOG).read()
        assert ks.claude_reset_clear("A", "full", "ridP") == {"outcome": "error", "text": "Seat A has no pending full reset to clear."}
        assert ks.claude_reset_clear("B", "fable", "ridF")["outcome"] == "error" and list(load_pcache()["credits_claims"]) == ["A:fable"]
        save_pcache({"credits": {"A": dict(ke)}})
        # an unconfirmed claim keeps its request id; the retry of the same grant reuses it; a settled answer drops it
        save_pcache({"credits": {"A": dict(ke)}})
        kc.clear(), post.extend([TimeoutError("t"), (200, {"result": "already_used"}), (200, {"result": "reset"})])
        rr_.clear()
        r_ = ks.claude_reset("A", "full", kf, nid)
        cl = load_pcache()["credits_claims"]
        assert r_["outcome"] == "error" and "unconfirmed (Claude could not be reached)" in r_["text"] and list(cl) == ["A:full"] and cl["A:full"]["id"] == "rid2"
        assert rr_ == []                                                                  # an unconfirmed reset changed nothing to read
        assert cl["A:full"]["gid"] == "g2"
        # the claim landed but its answer was lost: the next reading no longer lists g2 and offers g11; the retry still resends g2 with rid2
        save_pcache(dict(load_pcache(), credits={"A": dict(ke, grants=[g for g in ke["grants"] if g["id"] != "g2"])}))
        assert [g["id"] for g in usable_grants(load_pcache()["credits"]["A"], "full", KN)] == ["g11"]
        def bad_credits(*a, **k):
            Store.credits_read(ks, *a, **k)                                              # the read itself happens (its fetch is counted below), then fails
            raise PcacheError("cache unreadable")
        ks.credits_read = bad_credits                                                     # the credits re-read after a landed reset fails: still not reported as failed
        try:
            r_ = ks.claude_reset("A", "full", kf, nid)
        finally:
            del ks.credits_read
        assert r_ == {"outcome": "alreadyRedeemed", "text": "That reset was already applied; nothing more was used."}
        assert rr_ == [1], rr_                                                            # already applied: the reset happened, so its usage is read again too
        assert "credits read after the reset failed: PcacheError" in open(APPLOG).read()
        # reread_usage itself: the live Claude probe, then a forced sample; a probe that cannot run still takes the sample
        rs_ = Store.__new__(Store)
        rs_ord = []
        rs_.take = lambda force=False: rs_ord.append(("take", force))
        keep_pc = probe_claude
        try:
            globals()["probe_claude"] = lambda: rs_ord.append("probe") or 0
            rs_.reread_usage()
            assert rs_ord == ["probe", ("take", True)], rs_ord
            def bad_probe():
                raise OSError("no pwsh")
            globals()["probe_claude"] = bad_probe
            rs_ord.clear(), rs_.reread_usage()
            assert rs_ord == [("take", True)] and "usage read again -> OSError" in open(APPLOG).read(), rs_ord
            def bad_take(force=False):
                raise PcacheError("cache unreadable")
            globals()["probe_claude"] = lambda: 0
            rs_.take, rs_.lock, rs_.rebuild = bad_take, threading.RLock(), lambda now: rs_ord.append("rebuild")
            rs_ord.clear(), rs_.reread_usage()                                            # a landed reset is never reported as failed
            assert rs_ord == ["rebuild"] and "sample after the reset failed: PcacheError" in open(APPLOG).read(), rs_ord
            def bad_rebuild(now):
                raise PermissionError("usage-dashboard.html is read-only")
            rs_.rebuild = bad_rebuild
            rs_ord.clear(), rs_.reread_usage()                                            # the page export failing too still does not raise
            assert "page rebuild after the reset failed: PermissionError" in open(APPLOG).read()
        finally:
            globals()["probe_claude"] = keep_pc
        assert b'"grant_id": "g2", "request_id": "rid2"' in kc[2][2] and not any(b'"g11"' in (c[2] or b"") for c in kc)
        assert load_pcache()["credits_claims"] == {}
        save_pcache(dict(load_pcache(), credits={"A": dict(ke)}))
        ks.claude_reset("A", "full", kf, nid)
        assert b'"request_id": "rid3"' in kc[4][2]                                                          # a new claim, a new id
        # an unconfirmed claim does not expire: two days later the click still resends it, never a new grant
        save_pcache({"credits": {"A": dict(ke)}, "credits_claims": {"A:full": {"id": "ridOld", "gid": "g2", "at": int(time.time()) - 2 * DAY}}})
        post.append((200, {"result": "already_used"}))
        ks.claude_reset("A", "full", kf, nid)
        assert b'"grant_id": "g2", "request_id": "ridOld"' in kc[-2][2] and load_pcache()["credits_claims"] == {}, kc[-2]
        # a claim saved under the older per-grant key keeps its request id and moves to the seat-and-kind key
        save_pcache({"credits": {"A": dict(ke)}, "credits_claims": {"A:g2": {"id": "ridL", "at": KN}}})
        post.append(TimeoutError("t"))
        ks.claude_reset("A", "full", kf, nid)
        cl = load_pcache()["credits_claims"]
        assert b'"grant_id": "g2", "request_id": "ridL"' in kc[-2][2] and list(cl) == ["A:full"] and cl["A:full"]["id"] == "ridL" and cl["A:full"]["gid"] == "g2"
        # a resend turned away (429, 401/403, no credentials) keeps the earlier unconfirmed claim and its request id; a definite answer clears it
        for ans in ((429, None), (401, None), (403, None)):
            post.append(ans)
            ks.claude_reset("A", "full", kf, nid)
            cl = load_pcache()["credits_claims"]
            assert cl.get("A:full", {}).get("id") == "ridL" and b'"request_id": "ridL"' in kc[-2][2], (ans, cl)
        sv_ = load_pcache()
        save_pcache(dict(sv_, credits_claims={"B:full": {"id": "ridB", "gid": "g2", "at": 1}}))
        assert "organization is not known" in ks.claude_reset("B", "full", kf, nid)["text"] and load_pcache()["credits_claims"]["B:full"]["id"] == "ridB"
        save_pcache(sv_)
        post.append((200, {"result": "already_used"}))
        ks.claude_reset("A", "full", kf, nid)
        assert load_pcache()["credits_claims"] == {} and "(refused; the earlier claim is kept)" in open(APPLOG).read()
        # the page's resend names its claim: settled meanwhile (another window), or another claim now, it is refused, never a new claim
        n_ = len(kc)
        save_pcache({"credits": {"A": dict(ke)}})
        assert ks.claude_reset("A", "full", kf, nid, resend_rid="ridGone") == {"outcome": "error", "text": "That pending reset was already settled; reload to see the result."}
        save_pcache({"credits": {"A": dict(ke)}, "credits_claims": {"A:full": {"id": "ridNow", "gid": "g2", "at": 1}}})
        assert "already settled" in ks.claude_reset("A", "full", kf, nid, resend_rid="ridGone")["text"] and len(kc) == n_ and load_pcache()["credits_claims"]["A:full"]["id"] == "ridNow"
        post.append((200, {"result": "already_used"}))
        assert ks.claude_reset("A", "full", kf, nid, resend_rid="ridNow")["outcome"] == "alreadyRedeemed" and b'"request_id": "ridNow"' in kc[-2][2]
        # the cache write that settles a confirmed reset fails (locked, read-only): still reported as applied and logged. The claim stays pending, so the next Apply resends the SAME
        # request id and Claude answers "already applied": no second grant is spent. The same failure after an unconfirmed answer still raises
        save_pcache({"credits": {"A": dict(ke)}})
        keep_txn_ = pcache_txn
        posts_ = lambda: sum(c_[0] == "POST" for c_ in kc)
        def txn_after_post_(*a_, **k_):         # fails only a transaction taken after this call's own POST
            if posts_() > seen_[0]:
                raise PcacheError("cache locked")
            return keep_txn_(*a_, **k_)
        seen_ = [posts_()]
        post.append((200, {"result": "reset"}))
        try:
            globals()["pcache_txn"] = txn_after_post_
            r_ = ks.claude_reset("A", "full", kf, lambda: "ridTxn")
            assert r_["outcome"] == "redeemed", r_
            assert "claude reset: recording the reset failed: PcacheError: cache locked" in open(APPLOG).read()
            assert load_pcache()["credits_claims"]["A:full"]["id"] == "ridTxn" and load_pcache()["credits_claims"]["A:full"]["gid"] == "g2", load_pcache()["credits_claims"]
            seen_[0] = posts_()
            post.append((200, {"result": "cooldown"}))                                          # a definite answer that is not a landed reset: the claim must be cleared, so the failure raises
            try:
                ks.claude_reset("A", "full", kf, nid)
                assert False, "a failed write after a definite refusal must still raise"
            except PcacheError:
                pass
        finally:
            globals()["pcache_txn"] = keep_txn_
        save_pcache(dict(load_pcache(), credits={"A": dict(ke)}, credits_claims={"A:full": {"id": "ridTxn", "gid": "g2", "at": KN}}))
        post.append((200, {"result": "already_used"}))
        assert ks.claude_reset("A", "full", kf, nid)["outcome"] == "alreadyRedeemed" and b'"request_id": "ridTxn"' in [c_ for c_ in kc if c_[0] == "POST"][-1][2] and load_pcache()["credits_claims"] == {}
        # every other outcome
        for ans, oc, text, kept in [((200, {"result": "not_limited"}), "nothingToReset", "Seat A had nothing to reset right now.", False),
                                    ((200, {"result": "ineligible"}), "noCredit", "Claude says seat A has no 5-hour reset to apply.", False),
                                    ((200, {"result": "cooldown"}), "error", "Claude resets are cooling down. Try again later.", False),
                                    ((429, None), "error", "Claude is rate limiting resets.", False),
                                    ((401, None), "error", "Seat A needs to sign in to Claude again.", False),
                                    ((403, None), "error", "Seat A needs to sign in to Claude again.", False),
                                    ((200, {"result": "unavailable"}), "error", "unconfirmed (Claude did not confirm it)", True),
                                    ((200, {"result": "who knows"}), "error", "unconfirmed (HTTP 200)", True),
                                    ((200, ["x"]), "error", "unconfirmed (HTTP 200)", True),
                                    ((502, None), "error", "unconfirmed (HTTP 502)", True),
                                    ((0, "URLError"), "error", "unconfirmed (Claude could not be reached)", True)]:
            save_pcache({"credits": {"A": dict(ke)}})
            post.append(ans)
            r_ = ks.claude_reset("A", "session" if oc == "noCredit" else "fable", kf, nid)
            assert r_["outcome"] == oc and text in r_["text"], (ans, r_)
            assert bool(load_pcache().get("credits_claims")) is kept, (ans, load_pcache().get("credits_claims"))
        assert not post
        # nothing to claim, or no organization: no call at all
        n_ = len(kc)
        save_pcache({"credits": {"A": dict(ke, nextId=None), "B": dict(ke)}})
        assert ks.claude_reset("A", "fable", kf, nid) == {"outcome": "noCredit", "text": "Seat A has no fable reset to apply."} and len(kc) == n_
        assert ks.claude_reset("A", "weekly", kf, nid)["outcome"] == "noCredit" and len(kc) == n_
        r_ = ks.claude_reset("B", "fable", kf, nid)
        assert r_["outcome"] == "error" and "organization is not known" in r_["text"] and [c[0] for c in kc[n_:]] == ["GET"]   # only the re-read
        assert not load_pcache().get("credits_claims")                                           # a seat that cannot send saves no claim
        # B: provider-cache writers never drop what another process saved meanwhile (a pending reset claim): a sample merges only its own
        # changes after its slow provider reads, and a transaction waits for the lock and starts from the file as it then is
        stub = {k: globals()[k] for k in ("read_claude", "read_codex", "fetch_grok", "read_gemini", "read_gemini_api", "fetch_muse", "fetch_kimi")}
        NOAPI_ = lambda now_: (None, None)      # Antigravity's own login is never read here (this PC may have one): the language-server fallback is what the stubs below replace

        def mid_sample(now_):           # the server saves a claim while this sample is still reading providers
            o_ = load_pcache()
            o_.setdefault("credits_claims", {})["A:full"] = {"id": "ridX", "gid": "g2", "at": 1}
            save_pcache(o_)
            return None, "not readable"
        try:
            globals().update(read_claude=lambda: {}, read_codex=lambda *a_, **k_: ({}, {}), fetch_grok=lambda now_: (None, None), read_gemini_api=NOAPI_, fetch_muse=NOAPI_, fetch_kimi=NOAPI_, read_gemini=mid_sample)
            save_pcache({"credits": {"A": dict(ke)}})
            sample(KN, True)
            pc = load_pcache()
            assert pc["credits_claims"]["A:full"]["id"] == "ridX" and pc["notes"]["gemini"] == {"antigravity": "not readable"} and "grok" in pc, pc
        finally:
            globals().update(stub)
        held = threading.Event()

        def holder():                   # another process: holds the lock, then saves a claim 0.3 s later
            with pcache_lock():
                held.set()
                time.sleep(0.3)
                o_ = load_pcache()
                o_["credits_claims"]["B:full"] = {"id": "ridY", "gid": "g2", "at": 1}
                save_pcache(o_)
        th = threading.Thread(target=holder)
        th.start()
        held.wait(5)
        with pcache_txn() as c_:        # without the lock this would read before the claim and save after it
            time.sleep(0.6)
            c_["drift_run"] = 5
        th.join()
        pc = load_pcache()
        assert pc["credits_claims"]["B:full"]["id"] == "ridY" and pc["credits_claims"]["A:full"]["id"] == "ridX" and pc["drift_run"] == 5, pc
        # a provider cache that exists but cannot be parsed is never replaced by an empty one: a plain read sees {}, a read-modify-write raises and leaves the file
        # alone (one copy of it kept, named by its mtime); a missing file is {}; a save is on disk (fsync) before it replaces the old file
        good_, rd_ = open(PCACHE, "rb").read(), tempfile.mkdtemp()
        for bad_ in (b'{"credits": {"A": ', b"[1, 2]", bytes([255, 254]) + b" not utf-8"):
            with open(PCACHE, "wb") as fh_:
                fh_.write(bad_)
            assert load_pcache() == {}
            for attempt_ in range(2):
                try:
                    with pcache_txn() as c_:
                        c_["drift_run"] = 7
                    raise AssertionError("pcache_txn replaced an unreadable cache")
                except PcacheError:
                    pass
                try:
                    pcache_merge({}, {"x": 1})
                    raise AssertionError("pcache_merge replaced an unreadable cache")
                except PcacheError:
                    pass
            assert open(PCACHE, "rb").read() == bad_
            try:
                st.claude_reset_clear("A", "full", "ridX")                                      # a caller: the error reaches the HTTP handler's catch-all (500), the file stays
                raise AssertionError("claude_reset_clear replaced an unreadable cache")
            except PcacheError:
                pass
            assert open(PCACHE, "rb").read() == bad_
            st.hist = []                                            # this Store was built bare (no history loaded)
            rr_ = st.read_rollouts(JN, rd_)
            assert rr_ is None and open(PCACHE, "rb").read() == bad_      # the watermark is unknown: the import is skipped this tick (logged), not run as a first one
            copies_ = glob.glob(PCACHE + ".bad-*")
            assert len(copies_) == 1 and open(copies_[0], "rb").read() == bad_, copies_            # the same bad file is copied once
            os.remove(copies_[0])
        # the error says which file, where the copy is and what to do; an empty file (or one that is only a BOM / whitespace) is {} even strictly, and a BOM is skipped
        with open(PCACHE, "wb") as fh_:
            fh_.write(b"{broken")
        try:
            load_pcache(strict=True)
            raise AssertionError("no PcacheError")
        except PcacheError as e_:
            m_ = str(e_)
            assert PCACHE in m_ and PCACHE + ".bad-" in m_ and "check the seats' limits first" in m_.lower() and "deleting it forgets pending resets" in m_, m_
        for glob_ in glob.glob(PCACHE + ".bad-*"):
            os.remove(glob_)
        bom_ = bytes.fromhex("efbbbf")
        for empty_ in (b"", b"  " + bytes([10]), bom_):
            with open(PCACHE, "wb") as fh_:
                fh_.write(empty_)
            assert load_pcache(strict=True) == {} and load_pcache() == {}
            with pcache_txn() as c_:
                c_["drift_run"] = 3
            assert load_pcache() == {"drift_run": 3} and not glob.glob(PCACHE + ".bad-*")
        with open(PCACHE, "wb") as fh_:
            fh_.write(bom_ + b'{"drift_run": 4}')
        assert load_pcache(strict=True) == {"drift_run": 4}
        # load_extra / build: an unreadable cache is reported to the page (pcacheError), a readable one is not
        with open(PCACHE, "wb") as fh_:
            fh_.write(b"[1]")
        ex_ = load_extra()
        assert "cannot be read" in ex_["pcacheError"] and build([], 5, {}, False, ex_)["pcacheError"] == ex_["pcacheError"]
        for glob_ in glob.glob(PCACHE + ".bad-*"):
            os.remove(glob_)
        with open(PCACHE, "w") as fh_:
            fh_.write("{}")
        assert load_extra()["pcacheError"] is None and "pcacheError" not in build([], 5, {}, False, load_extra())
        assert load_extra()["update"]["checkout"] is in_checkout()                                           # the banner needs to know: a git checkout is updated with git, not by the page
        # the drift file is read from STATE (where drift_check's --state writes it), not ROOT: QUOTA_STATE_DIR redirects both
        keep_state_ = globals()["STATE"]
        globals()["STATE"] = os.path.join(os.path.dirname(PCACHE), "state-dir")
        os.makedirs(STATE)
        try:
            with open(os.path.join(STATE, ".rotator-drift.json"), "w") as fh_:
                fh_.write('{"checked": 2, "ref": "r", "differing": ["x.py"]}')
            assert (load_extra()["drift"] or {}).get("differing") == ["x.py"]
        finally:
            globals()["STATE"] = keep_state_
            shutil.rmtree(os.path.join(os.path.dirname(PCACHE), "state-dir"))
        # a read that fails with an OSError is retried (twice, 0.2 s apart): a one-off PermissionError shows no banner, one that persists does; bad content never waits
        real_lp_, tries_ = globals()["load_pcache"], []

        def flaky_lp_(strict=False, fail=1, cause=PermissionError("sharing violation")):
            if strict:
                tries_.append(1)
                if len(tries_) <= fail:
                    raise PcacheError("PCACHE cannot be read (%s)" % type(cause).__name__) from cause
            return {}
        globals()["load_pcache"] = flaky_lp_
        try:
            assert load_extra()["pcacheError"] is None and len(tries_) == 2                                  # failed once, then read
            tries_.clear()
            globals()["load_pcache"] = lambda strict=False: flaky_lp_(strict, fail=9)
            ex_ = load_extra()
            assert "cannot be read" in ex_["pcacheError"] and len(tries_) == 3, (ex_["pcacheError"], tries_)   # still failing after the retries: the banner
            tries_.clear()
            globals()["load_pcache"] = lambda strict=False: flaky_lp_(strict, fail=9, cause=ValueError("bad json"))
            assert "cannot be read" in load_extra()["pcacheError"] and len(tries_) == 1                    # a parse failure is final at once
        finally:
            globals()["load_pcache"] = real_lp_
        shutil.rmtree(rd_, ignore_errors=True)
        os.remove(PCACHE)
        assert load_pcache(strict=True) == {}
        with pcache_txn() as c_:
            c_["drift_run"] = 9
        assert load_pcache() == {"drift_run": 9} and not glob.glob(PCACHE + ".bad-*")
        syncs_, real_fsync_ = [], os.fsync
        os.fsync = lambda fd: (syncs_.append(fd), real_fsync_(fd))[1]
        try:
            save_pcache({"a": 1})
        finally:
            os.fsync = real_fsync_
        assert len(syncs_) == 1 and load_pcache() == {"a": 1}
        with open(PCACHE, "wb") as fh_:
            fh_.write(good_)
        # the HTTP guards, on a spare loopback port with a fake store
        hs = Store.__new__(Store)
        hs.lock, hs.refreshing, hs.blob, hc = threading.RLock(), threading.Lock(), {}, []
        hs.claude_reset = lambda seat, kind: (hc.append((seat, kind)), {"outcome": "redeemed", "text": "ok"})[1]
        srv = ThreadingHTTPServer(("127.0.0.1", 0), __import__("http.server").server.BaseHTTPRequestHandler)
        port = srv.server_address[1]
        srv.RequestHandlerClass = make_handler(hs, port)
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def hp(body, host="127.0.0.1:%d" % port, app="1", path="/api/claude-reset"):
            cn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            try:
                cn.request("POST", path, raw, dict({"Host": host, "Content-Type": "application/json"}, **({"X-Quota-App": app} if app else {})))
                rp = cn.getresponse()
                out = (rp.status, rp.read())
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                if len(raw) <= 1024:
                    raise
                out = (400, b"")                  # an oversized body is refused unread; Windows may abort the send before the 400 is read
            cn.close()
            return out
        try:
            ok_ = {"seat": "A", "kind": "fable"}
            assert hp(ok_, host="evil.example:%d" % port)[0] == 403 and hp(ok_, app=None)[0] == 403 and hp(ok_, app="0")[0] == 403 and not hc
            for bad in ({"seat": "Z", "kind": "fable"}, {"seat": "A/../B", "kind": "fable"}, {"seat": "a", "kind": "fable"}, {"seat": "A", "kind": "other"},
                        {"seat": "A", "kind": ["fable"]}, {"seat": "A"}, {"seat": "A", "kind": "fable", "pad": "x" * 1100}, ["A"], b"not json", b""):
                assert hp(bad)[0] == 400, bad
            assert not hc
            st_, body_ = hp(dict(ok_, grant_id="g9"))                                                       # a grant id from the page is ignored
            assert st_ == 200 and json.loads(body_) == {"outcome": "redeemed", "text": "ok"} and hc == [("A", "fable")]
            hs.refreshing.acquire()
            assert hp(ok_)[0] == 409 and len(hc) == 1                                                       # single flight with refresh and the Codex reset
            hs.refreshing.release()
            globals()["credits_enabled"] = lambda cfg=None: False
            assert hp(ok_)[0] == 404 and len(hc) == 1                                                       # the kill switch
            # the hand clear of an unconfirmed Codex reset: the same guards, single flight with every other action
            hs.codex_reset_clear = lambda seat, rid: (hc.append(("clear", seat, rid)), {"outcome": "ok", "text": "c"})[1]
            keep_ch, cp_ = codex_homes, "/api/codex-reset-clear"
            globals()["codex_homes"] = lambda cdir=None: ["A", "B"]
            try:
                assert hp({"seat": "A"}, path=cp_, app=None)[0] == 403 and hp({"seat": "A"}, host="evil.example:%d" % port, path=cp_)[0] == 403
                assert hp({"seat": "Z"}, path=cp_)[0] == 400 and hp(b"x", path=cp_)[0] == 400 and hp({"seat": "A", "requestId": 5}, path=cp_)[0] == 400 and hp({"seat": "A", "requestId": ["x"]}, path=cp_)[0] == 400 and len(hc) == 1
                hs.refreshing.acquire()
                assert hp({"seat": "A"}, path=cp_)[0] == 409 and len(hc) == 1
                hs.refreshing.release()
                for body_in, want in (({"seat": "A", "requestId": "rid9"}, "rid9"), ({"seat": "A", "requestId": ""}, ""), ({"seat": "A"}, None)):      # the page's request id reaches the store; absent stays absent
                    st_, body_ = hp(body_in, path=cp_)
                    end_ = time.time() + 5                  # the handler releases the lock in `finally`, just after the reply is sent
                    while hs.refreshing.locked() and time.time() < end_:
                        time.sleep(0.02)
                    assert st_ == 200 and json.loads(body_)["outcome"] == "ok" and hc[-1] == ("clear", "A", want) and not hs.refreshing.locked()
            finally:
                globals()["codex_homes"] = keep_ch
            # the hand clear of a pending Claude claim: the same guards (origin header, loopback host, body size), a known seat and kind, single flight
            hs.claude_reset_clear = lambda seat, kind, rid: (hc.append(("cclear", seat, kind, rid)), {"outcome": "ok", "text": "c"})[1]
            cc_, n_ = "/api/claude-reset-clear", len(hc)
            okc_ = dict(ok_, requestId="rid1")                       # a clear names the claim the page showed
            assert hp(okc_, path=cc_, app=None)[0] == 403 and hp(okc_, host="evil.example:%d" % port, path=cc_)[0] == 403 and hp(okc_, path=cc_, app="0")[0] == 403
            for bad in ({"seat": "Z", "kind": "fable"}, {"seat": "A/../B", "kind": "fable"}, {"seat": "A", "kind": "other"}, {"seat": "A", "kind": ["fable"]}, {"seat": "A"}, ok_, dict(okc_, requestId=5), dict(okc_, requestId=None),
                        {"seat": "A", "kind": "fable", "pad": "x" * 1100}, ["A"], b"not json", b""):
                assert hp(bad, path=cc_)[0] == 400, bad
            hs.refreshing.acquire()
            assert hp(okc_, path=cc_)[0] == 409
            hs.refreshing.release()
            assert len(hc) == n_
            st_, body_ = hp(okc_, path=cc_)
            end_ = time.time() + 5
            while hs.refreshing.locked() and time.time() < end_:
                time.sleep(0.02)
            assert st_ == 200 and json.loads(body_)["outcome"] == "ok" and hc[-1] == ("cclear", "A", "fable", "rid1") and not hs.refreshing.locked()
            # a Claude seat label may hold digits, "_" and "-" (any folder with a token.txt): the reset and the clear take it; a Codex-style letters-only check would refuse every request
            keep_ts_, keep_ce_ = token_seats, credits_enabled
            globals()["token_seats"], globals()["credits_enabled"] = (lambda: ["A", "Work1", "work-1"]), (lambda cfg=None: True)
            try:
                for sd_ in ("Work1", "work-1"):
                    for path_, body__, want in (("/api/claude-reset", {"seat": sd_, "kind": "fable"}, (sd_, "fable")), (cc_, {"seat": sd_, "kind": "fable", "requestId": "rid1"}, ("cclear", sd_, "fable", "rid1"))):
                        st_, body_ = hp(body__, path=path_)
                        end_ = time.time() + 5
                        while hs.refreshing.locked() and time.time() < end_:
                            time.sleep(0.02)
                        assert st_ == 200 and hc[-1] == want, (path_, sd_, st_, body_)
                n_ = len(hc)
                for sd_ in ("Work2", "work-2", "a.b", "a b"):
                    assert hp({"seat": sd_, "kind": "fable"})[0] == 400 and hp({"seat": sd_, "kind": "fable", "requestId": "rid1"}, path=cc_)[0] == 400
                assert len(hc) == n_
            finally:
                globals()["token_seats"], globals()["credits_enabled"] = keep_ts_, keep_ce_
            # an unreadable provider cache: the reset and clear handlers answer 500 with the PcacheError's message (what to do), not just the exception type
            def boom_(*args, **kw):
                raise PcacheError("MSG-FROM-PCACHE")
            hs.claude_reset, hs.claude_reset_clear, hs.codex_reset_clear = boom_, boom_, boom_
            globals()["credits_enabled"] = lambda cfg=None: True
            globals()["codex_homes"] = lambda cdir=None: ["A", "B"]
            try:
                for path_, body__ in (("/api/claude-reset", ok_), (cc_, okc_), ("/api/codex-reset-clear", {"seat": "A"})):
                    st_, body_ = hp(body__, path=path_)
                    end_ = time.time() + 5
                    while hs.refreshing.locked() and time.time() < end_:
                        time.sleep(0.02)
                    assert st_ == 500 and json.loads(body_) == {"outcome": "error", "text": "MSG-FROM-PCACHE"} and not hs.refreshing.locked(), (path_, st_, body_)
            finally:
                globals()["codex_homes"] = keep_ch
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        globals().update(keep)
        _ver[:] = [0, ""]
        __import__("shutil").rmtree(kd, ignore_errors=True)
    # L: the dashboard's switch actions - which seats each rotator can use, the argv per action (an injected runner; no rotator ever runs), the outcome
    # text (no tokens, no emails), the badges/buttons in the blob, and the HTTP guards on a spare loopback port with a fake store.
    ld = __import__("tempfile").mkdtemp(prefix="qsw-")
    keep = {k: globals()[k] for k in ("APPLOG", "switch_targets")}
    try:
        here, cli_r, app_r, cx_r = (os.path.join(ld, x) for x in ("here", "cli", "app", "codex"))
        for d, names, need in ((cli_r, ("A", "B", ".inactive", "_old", "C1", "D"), "token.txt"), (app_r, ("A", "B", "C"), "config.json"),
                               (os.path.join(cx_r, "homes"), ("A", "B", "Z"), "auth.json")):
            for n in names:
                os.makedirs(os.path.join(d, n))
                if n not in ("D", "C", "Z"):                              # D/C/Z: a seat folder with nothing to switch to
                    open(os.path.join(d, n, need), "w").close()
        os.makedirs(here)
        assert switch_targets(here, cli_r, app_r, cx_r) == {}                                                   # no rotator next to this script
        for n in ("claude-cli-account.ps1", "claude-app-rotator.ps1"):
            open(os.path.join(here, n), "w").close()
        tg = switch_targets(here, cli_r, app_r, cx_r)
        assert tg == {"claude": {"cli": ["A", "B"], "app": ["A", "B"]}}, tg                                     # no Codex rotator here: no Codex buttons
        open(os.path.join(here, "codex-app-rotator.ps1"), "w").close()
        tg = switch_targets(here, cli_r, app_r, cx_r)
        assert tg["codex"] == {"both": ["A", "B"]}, tg
        # argv per action: a list, the script next to this one, the exact flags
        ps = lambda n: ["pwsh", "-NoProfile", "-File", os.path.join(here, n)]
        assert switch_argv("claude", "cli", "B", here) == ps("claude-cli-account.ps1") + ["--switch", "B", "--no-usage"]
        assert switch_argv("claude", "app", "B", here) == ps("claude-app-rotator.ps1") + ["--switch", "B", "--relaunch"]
        assert switch_argv("claude", "best", None, here) == ps("claude-cli-account.ps1") + ["--switch", "best", "--no-usage"]
        assert switch_argv("codex", "both", "A", here) == ps("codex-app-rotator.ps1") + ["--switch", "A"]
        assert switch_argv("codex", "best", None, here) == ps("codex-app-rotator.ps1") + ["--rotate"]
        # validation
        assert switch_check({"provider": "claude", "role": "cli", "seat": "A"}, tg) == ("claude", "cli", "A")
        assert switch_check({"provider": "claude", "role": "best", "seat": "x/../y"}, tg) == ("claude", "best", None)     # best ignores any seat
        assert switch_check({"provider": "codex", "role": "both", "seat": "B"}, tg) == ("codex", "both", "B")
        for bad in ({"provider": "claude", "role": "cli", "seat": "D"}, {"provider": "claude", "role": "app", "seat": "C"}, {"provider": "codex", "role": "both", "seat": "Z"},
                    {"provider": "claude", "role": "cli", "seat": "a"}, {"provider": "claude", "role": "cli", "seat": "A/../B"}, {"provider": "claude", "role": "cli", "seat": ["A"]},
                    {"provider": "claude", "role": "cli"}, {"provider": "claude", "role": "both", "seat": "A"}, {"provider": "codex", "role": "cli", "seat": "A"},
                    {"provider": "codex", "role": "app", "seat": "A"}, {"provider": "grok", "role": "best"}, {"provider": ["claude"], "role": "cli", "seat": "A"},
                    {"provider": "claude", "role": {"x": 1}, "seat": "A"}, ["claude"], None, "x"):
            assert switch_check(bad, tg) is None, bad
        assert switch_check({"provider": "codex", "role": "best"}, {"claude": tg["claude"]}) is None                # no Codex rotator: no Codex best
        assert switch_check({"provider": "claude", "role": "best"}, {"claude": {"app": ["A"]}}) is None              # Claude best needs the CLI rotator
        # outcome text: the last unindented line, colour codes gone, tokens and emails redacted
        tok = "sk-ant-oat01-" + "x" * 50
        o_ = switch_outcome(0, "\x1b[32mActive CLI account -> 'B' (someone@example.com).\x1b[0m\r\n  New terminals + VS Code use it immediately\r\n\r\n")
        assert o_ == {"outcome": "ok", "text": "Done: Active CLI account -> 'B' ([email])."}, o_
        o_ = switch_outcome(1, "ABORTED: still running, token " + tok + " Bearer abc.def and " + "Q" * 45)
        assert o_["outcome"] == "error" and o_["text"].startswith("Failed (exit 1): ABORTED") and "sk-ant" not in o_["text"] and "abc.def" not in o_["text"] and "Q" * 40 not in o_["text"], o_
        assert switch_outcome(3, "") == {"outcome": "error", "text": "Failed (exit 3)."} and switch_outcome(0, None)["text"] == "Done."
        assert len(switch_outcome(0, "y " * 300)["text"]) <= 206
        assert switch_outcome(0, "  only indented\n")["text"] == "Done: only indented"
        # the runner: argv as given, no window, waits ROTATOR_TIMEOUT for a Claude app --relaunch and SWITCH_TIMEOUT for anything else; stderr when stdout is empty; a missing pwsh is an error, never a raise; a rotator
        # that outlives the wait is handed back still running, never killed
        seen = []

        class P_:
            """A fake rotator process: finishes at once, or (slow) outlives every timed wait and finishes only when `go` is set. Records kill/terminate."""
            def __init__(self, rc, out, err=b"", slow=False):
                self.rc, self.outs, self.slow, self.go, self.calls, self.returncode, self.pid = rc, (out, err), slow, threading.Event(), [], None, 4242

            def communicate(self, timeout=None):
                self.calls.append(("communicate", timeout))
                if self.slow and timeout is not None:
                    raise subprocess.TimeoutExpired("pwsh", timeout)
                if self.slow:
                    assert self.go.wait(10), "fake rotator never released"
                self.returncode = self.rc
                return self.outs

            def kill(self):
                self.calls.append("kill")

            def terminate(self):
                self.calls.append("terminate")

        def pop(proc):
            return lambda argv, **kw: (seen.append((argv, kw)), proc)[1]
        a_ = switch_argv("claude", "app", "B", here)
        p_ = P_(0, b"Relaunched the Claude app on seat B.\r\n")
        assert run_switch(a_, pop(p_)) == ({"outcome": "ok", "text": "Done: Relaunched the Claude app on seat B."}, None) and p_.calls == [("communicate", ROTATOR_TIMEOUT)]
        assert seen[0][0] == a_ and ROTATOR_TIMEOUT == 510 and SWITCH_TIMEOUT == 120 and seen[0][1]["stdin"] == subprocess.DEVNULL and seen[0][1]["stdout"] == seen[0][1]["stderr"] == subprocess.PIPE
        assert seen[0][1]["creationflags"] == (0x08000040 if os.name == "nt" else 0) and "shell" not in seen[0][1] and "timeout" not in seen[0][1]
        assert run_switch(a_, pop(P_(1, b"  \r\n", b"pwsh: boom\r\n"))) == ({"outcome": "error", "text": "Failed (exit 1): pwsh: boom"}, None)
        for o_ in (switch_argv("codex", "both", "B", here), switch_argv("codex", "best", None, here), switch_argv("claude", "cli", "B", here)):
            p_ = P_(0, b"ok\r\n")
            assert run_switch(o_, pop(p_))[0]["outcome"] == "ok" and p_.calls == [("communicate", SWITCH_TIMEOUT)], (o_, p_.calls)

        def gone(argv, **kw):
            raise FileNotFoundError("pwsh")
        assert run_switch(a_, gone) == ({"outcome": "error", "text": "The rotator could not run: FileNotFoundError."}, None)
        p_ = P_(0, b"", slow=True)
        assert run_switch(a_, pop(p_)) == ({"outcome": "running", "text": SWITCH_RUNNING}, p_) and p_.calls == [("communicate", ROTATOR_TIMEOUT)]       # no kill, no terminate
        # a rotator that leaves a detached child holding NO pipes (the sidebar sync's --verify, which waits for the app for up to 30 min) must not hold
        # run_switch: it returns with the rotator, while that child is still running (a child holding the stdout pipe would make communicate wait for it)
        done_ = os.path.join(ld, "detached-done.txt")
        kid_ = "import time; time.sleep(25); open(%r, 'w').close()" % done_
        rot_ = ("import subprocess, sys; subprocess.Popen([sys.executable, '-c', %r], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
                "close_fds=True); print('Relaunched the Claude app on seat B. Sidebar: nothing to sync.')" % kid_)
        r_, p_ = run_switch([sys.executable, "-c", rot_])
        assert r_ == {"outcome": "ok", "text": "Done: Relaunched the Claude app on seat B. Sidebar: nothing to sync."} and p_ is None and not os.path.exists(done_), (r_, p_)
        for _ in range(100):                                   # the child did keep running: it finishes on its own (nothing is killed)
            if os.path.exists(done_):
                break
            time.sleep(0.5)
        assert os.path.exists(done_), "the detached child never finished"
        # the sidebar sync's result rides on the last unindented line, which the dashboard shows (200 characters)
        sb_ = "Relaunched the Claude app on seat D. Sidebar: skipped (the stage did not finish in 60 s) - see C:\\Users\\User\\.claude-app-seats\\.sidebar-sync-work\\20261125-101010\\report.txt"
        assert switch_outcome(0, "Switched.\r\n" + sb_ + "\r\n")["text"] == "Done: " + sb_ and len("Done: " + sb_) < 200
        assert switch_outcome(0, sb_ + "\r\n  indented detail\r\n")["text"] == "Done: " + sb_
        # a compound line as the rotator now writes it: the notice that needs attention FIRST, no report path in it (the path is on an indented line before it)
        rp_ = "  sidebar report: C:\\Users\\User\\.claude-app-seats\\.sidebar-sync-work\\20261126-101010-1a2b3c4d\\report.txt"
        cl_ = "Sidebar: edits on C not synced; skipped (the staged copy could not be installed; seat D's own pins were used). Relaunched the Claude app on seat D."
        o_ = switch_outcome(0, "Switched the Claude app login to profile 'D'.\r\n" + rp_ + "\r\n" + cl_ + "\r\n")
        assert o_ == {"outcome": "ok", "text": "Done: " + cl_} and len(o_["text"]) < 200 and "edits on C not synced" in o_["text"], o_
        # the worst case: a long partial reason that the cap cuts. The notice is at the START, so it survives; nothing actionable sits behind a path
        long_ = ("Sidebar: edits on C, E not synced; partial (config not changed (refused: config not changed ([Errno 2] No such file or directory: "
                 "'C:\\Users\\User\\AppData\\Roaming\\Claude\\claude_desktop_config.json'))) last check: 3 differences Relaunched the Claude app on seat D.")
        o_ = switch_outcome(0, rp_ + "\r\n" + long_ + "\r\n")
        assert len(long_) > 200 and o_["text"].startswith("Done: Sidebar: edits on C, E not synced; partial") and len(o_["text"]) <= 206, o_
        # exit 3 (the switch stood, the app was not reopened): the capped note (80 characters, Format-LastLine) plus the instruction still fit the 200 cap, so "open the app yourself" survives
        note80_ = "Sidebar: edits on C, E not synced; partial (conf... last check: 3 differences"      # the rotator's Add-VerifyNote: the cut note plus the last check, 80 characters in all
        e3_ = note80_ + " Switched to seat D; reopening deferred: history sync busy, open the app yourself."
        o_ = switch_outcome(3, rp_ + "\r\n" + e3_ + "\r\n")
        assert len(note80_) <= 80 and o_["text"] == "Failed (exit 3): " + e3_ and len(o_["text"]) < 200 and o_["text"].endswith("open the app yourself."), o_
        # Store.switch: runs the argv for the action, logs without tokens, rebuilds (which re-reads in_use)
        globals()["APPLOG"] = os.path.join(ld, "log.txt")
        fs = Store.__new__(Store)
        fs.lock, rb = threading.RLock(), []
        fs.rebuild = lambda now: rb.append(now)
        seen.clear()
        assert fs.switch("codex", "best", None, pop(P_(0, b"The app will come up on the new account. " + tok.encode())), here)["outcome"] == "ok"
        assert [x[0] for x in seen] == [ps("codex-app-rotator.ps1") + ["--rotate"]] and len(rb) == 1
        lg = open(APPLOG, encoding="utf-8").read()
        assert "switch: codex best -> Done: The app will come up on the new account." in lg and "sk-ant" not in lg, lg
        # the blob: per-seat roles minus the role the seat holds; the header button only with its rotator
        sh_ = [{"t": 5, "s": {k: {"w": 0.1, "wr": 9, "ts": 5} for k in "ABD"}, "codex": {k: {"w": 0.1, "wr": 9, "ts": 5} for k in "AB"}}]
        sp = build(sh_, 6, {}, True, {"switch": tg, "inUse": {"claude": {"cli": "A", "app": "B"}, "codex": {"app": "A"}}})["providers"]
        assert [a_.get("switch") for a_ in sp[0]["accounts"]] == [["app"], ["cli"], None] and sp[0]["best"] is True       # D has no token: no button
        assert [a_.get("switch") for a_ in sp[1]["accounts"]] == [None, ["both"]] and sp[1]["best"] is True
        sp = build(sh_, 6, {}, True, {"switch": {"claude": {"app": ["A"]}}})["providers"]
        assert "best" not in sp[0] and "best" not in sp[1] and sp[0]["accounts"][0]["switch"] == ["app"] and "switch" not in sp[1]["accounts"][0]
        # the HTTP guards
        globals()["switch_targets"] = lambda *a, **k: tg
        hs = Store.__new__(Store)
        hs.lock, hs.refreshing, hs.blob, hc = threading.RLock(), threading.Lock(), {}, []
        hs.switch = lambda p, r, s: (hc.append((p, r, s)), {"outcome": "ok", "text": "Done.", "since": 12345.5})[1]     # Store.switch's reply names its switch
        srv = ThreadingHTTPServer(("127.0.0.1", 0), __import__("http.server").server.BaseHTTPRequestHandler)
        port = srv.server_address[1]
        srv.RequestHandlerClass = make_handler(hs, port)
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def hq(body, host="127.0.0.1:%d" % port, app="1"):
            cn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            try:
                cn.request("POST", "/api/switch", raw, dict({"Host": host, "Content-Type": "application/json"}, **({"X-Quota-App": app} if app else {})))
                rp = cn.getresponse()
                out = (rp.status, rp.read())
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                if len(raw) <= 1024:
                    raise
                out = (400, b"")                  # an oversized body is refused unread; Windows may abort the send before the 400 is read
            cn.close()
            return out
        def hg():
            cn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            cn.request("GET", "/api/switch", headers={"Host": "127.0.0.1:%d" % port})
            rp = cn.getresponse()
            out = (rp.status, json.loads(rp.read()))
            cn.close()
            return out
        try:
            ok_ = {"provider": "claude", "role": "app", "seat": "B"}
            assert hq(ok_, host="evil.example:%d" % port)[0] == 403 and hq(ok_, host="127.0.0.1:1")[0] == 403 and hq(ok_, app=None)[0] == 403 and hq(ok_, app="0")[0] == 403 and not hc
            for bad in ({"provider": "claude", "role": "app", "seat": "C"}, {"provider": "claude", "role": "app", "seat": "B;calc"}, {"provider": "codex", "role": "cli", "seat": "A"},
                        dict(ok_, pad="x" * 1100), ["claude"], b"not json", b""):
                assert hq(bad)[0] == 400, bad
            assert not hc
            st_, body_ = hq(ok_)
            assert st_ == 200 and json.loads(body_) == {"outcome": "ok", "text": "Done.", "since": 12345.5} and hc == [("claude", "app", "B")]
            assert hq({"provider": "codex", "role": "best", "seat": "A"})[0] == 200 and hc[-1] == ("codex", "best", None)
            hs.refreshing.acquire()
            assert hq(ok_)[0] == 409 and len(hc) == 2                                                       # single flight with refresh and the resets
            hs.refreshing.release()
            hs.switch = lambda p, r, s: 1 / 0
            assert hq(ok_)[0] == 500 and hs.refreshing.acquire(timeout=5)                                   # a crash still releases the lock (just after the reply)
            hs.refreshing.release()
            # a rotator that outlives the 510 s wait: 202 + "still switching", never killed, the lock held (409) until it exits, then logged, rebuilt, released
            hs.rebuild, rb = (lambda now: rb.append(now)), []
            p_ = P_(0, b"Relaunched the Claude app on seat B.\r\n", slow=True)
            hs.switch = lambda p, r, s: Store.switch(hs, p, r, s, pop(p_), here)
            st_, body_ = hq(ok_)
            post_ = json.loads(body_)
            post_since = post_.pop("since")
            assert st_ == 202 and post_ == {"outcome": "running", "text": SWITCH_RUNNING}, (st_, body_)
            assert hq(ok_)[0] == 409 and hq(ok_)[0] == 409 and not hs.refreshing.acquire(blocking=False) and not rb
            g_ = hg()
            since_ = g_[1].pop("since")
            assert post_since == since_                                                                      # POST's since is the one GET reports
            assert g_[0] == 200 and abs(since_ - time.time()) < 300 and g_[1] == {"running": True, "what": "claude app B", "result": None}, g_     # the page's poll: still running, and since when
            assert "switch: claude app B -> still running after 510 s (pid 4242); waiting for it" in open(APPLOG, encoding="utf-8").read()
            p_.go.set()
            for _ in range(500):
                if hs.refreshing.acquire(blocking=False):
                    break
                time.sleep(0.01)
            else:
                raise AssertionError("the waiter never released the lock")
            hs.refreshing.release()
            assert p_.calls == [("communicate", ROTATOR_TIMEOUT), ("communicate", None)] and len(rb) == 1, p_.calls        # waited with no bound; no kill, no terminate
            assert "switch: claude app B -> Done: Relaunched the Claude app on seat B." in open(APPLOG, encoding="utf-8").read()
            g_ = hg()
            assert g_[0] == 200 and g_[1]["running"] is False and g_[1]["what"] is None and g_[1]["result"] == {"outcome": "ok", "text": "Done: Relaunched the Claude app on seat B.", "since": since_} and g_[1]["since"] == since_, g_     # the result names the switch it belongs to
            hs.switch = lambda p, r, s: Store.switch(hs, p, r, s, pop(P_(0, b"ok")), here)
            st_, body_ = hq(ok_)
            assert st_ == 200 and hs.refreshing.acquire(timeout=5)
            hs.refreshing.release()
            g_ = hg()
            assert g_[1]["running"] is False and g_[1]["since"] >= since_ and g_[1]["result"]["since"] == g_[1]["since"], g_     # the result names the switch that produced it
            assert json.loads(body_)["since"] == g_[1]["since"] and json.loads(body_)["outcome"] == "ok"                      # and so does the 200 POST
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        globals().update(keep)
        __import__("shutil").rmtree(ld, ignore_errors=True)
    # icons: a valid PNG signature and an ICO header
    assert png(16)[:8] == b"\x89PNG\r\n\x1a\n" and ico(png(16))[:6] == b"\0\0\1\0\1\0"
    # --state-dir: the logon task's only way to name the state folder (a task does not inherit the installing shell's QUOTA_STATE_DIR)
    assert state_arg(["x", "--serve", "--state-dir", "D:/s"]) == "D:/s" and state_arg(["x", "--serve"]) is None
    assert state_arg(["x", "--state-dir"]) is None and state_arg(["x", "--state-dir", "--serve"]) is None
    sd_ = tempfile.mkdtemp()
    try:
        probe_ = ("import importlib.util, os, sys; d = sys.argv[2]; sys.argv = ['usage-history.py', '--serve', '--state-dir', d]; "
                  "s = importlib.util.spec_from_file_location('uh', %r); m = importlib.util.module_from_spec(s); s.loader.exec_module(m); "
                  "print(m.STATE + '|' + m.HIST + '|' + m.PCACHE + '|' + os.environ['QUOTA_STATE_DIR'])") % os.path.abspath(__file__)
        env_ = dict(os.environ, QUOTA_STATE_DIR=os.path.join(sd_, "from-env"))
        out_ = subprocess.run([sys.executable, "-B", "-c", probe_, "unused", sd_], capture_output=True, text=True, env=env_, timeout=60)
        assert out_.stdout.strip().split("|") == [sd_, os.path.join(sd_, ".usage-history.jsonl"), os.path.join(sd_, ".usage-providers.json"), sd_], (out_.stdout, out_.stderr[-400:])
    finally:
        shutil.rmtree(sd_, ignore_errors=True)
    ins_ = open(os.path.join(HERE, "usage-app-install.ps1"), encoding="utf-8-sig").read()
    act_ = [ln for ln in ins_.splitlines() if "New-ScheduledTaskAction" in ln]
    set_ = ins_.split("New-ScheduledTaskSettingsSet", 1)[1].split("Register-ScheduledTask", 1)[0]
    assert re.search(r"-Priority 6\b", set_), set_      # 6: Normal class (7 is Below Normal and reportedly lowers disk and memory priority too); --serve then lowers its CPU class to Below Normal
    assert len(act_) == 1 and "$stateArg" in act_[0] and "--state-dir" in ins_.split("New-ScheduledTaskAction")[0], act_
    # the installer's quoting survives the Windows command-line parse a task's arguments go through: spaces, a trailing backslash, a drive root
    qfn_ = [ln for ln in ins_.splitlines() if ln.startswith("function Quote-Arg")]
    pwsh_ = shutil.which("pwsh")
    assert len(qfn_) == 1, "usage-app-install.ps1 must keep Quote-Arg on one line, or this check cannot run it"
    if os.name == "nt" and pwsh_:
        qd_ = tempfile.mkdtemp()
        try:
            echo_ = os.path.join(qd_, "echo.py")
            open(echo_, "w").write("import sys, json; print(json.dumps(sys.argv[1:]))")
            for raw_ in ("D:\\my state\\", "D:\\", "C:\\a b\\c"):
                q_ = subprocess.run([pwsh_, "-NoProfile", "-Command", qfn_[0] + "; Quote-Arg '" + raw_ + "'"], capture_output=True, text=True, timeout=60).stdout.strip()
                got_ = subprocess.run('"%s" "%s" --serve --state-dir %s --port 1' % (sys.executable, echo_, q_), capture_output=True, text=True, timeout=60).stdout
                assert json.loads(got_) == ["--serve", "--state-dir", raw_, "--port", "1"], (raw_, q_, got_)
        finally:
            shutil.rmtree(qd_, ignore_errors=True)
    say("usage-history selftest: ok")


def main():
    lower_priority()
    if "--selftest" in sys.argv:
        return selftest()
    if "--make-icons" in sys.argv:
        return make_icons()
    os.makedirs(STATE, exist_ok=True)

    def arg(flag, default):
        return int(sys.argv[sys.argv.index(flag) + 1]) if flag in sys.argv else default
    if "--backfill" in sys.argv:
        return backfill(arg("--days", 7))
    if "--backtest" in sys.argv:
        set_weights(load_extra()["weights"])
        say(backtest_table(backtest(load()))[0])
        return 0
    if "--serve" in sys.argv:
        return serve(arg("--port", 8787), arg("--wait-port", 0), sys.argv[sys.argv.index("--ready-file") + 1] if "--ready-file" in sys.argv else None)
    now = time.time()
    hist = load() if "--render" in sys.argv else one_shot(now)
    render(build(hist, now, load_emails(), extra=load_extra()))


if __name__ == "__main__":
    sys.exit(main())
