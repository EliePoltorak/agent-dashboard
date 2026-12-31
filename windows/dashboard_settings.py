#!/usr/bin/env python3
"""dashboard_settings.py - the Agent Dashboard's Settings panel, server side.

Routes (all on the dashboard's own loopback server; usage-history.py only delegates to serve()):
  GET  /settings.js               the drawer's script (settings.js next to this file)
  GET  /api/settings/seats        every provider's seats, removed seats, what each provider can do
  GET  /api/settings/automation   scheduled tasks, rotate proxy, keepalive, auto-resume
  GET  /api/settings/update       autoUpdate, installed commit, last check, what differs
  GET  /api/settings/job?id=      a background job: state and the last lines of its output
  POST /api/settings/action       {"action": ..., ...}
Every request under /api/settings/, GET or POST, needs the X-Quota-App header like the dashboard's other POSTs (GET /settings.js does not).

Rules: every action calls an existing rotator / system entry point as an argv list (no shell string, no page text in a command); a label is
^[A-Za-z0-9_-]{1,32}$ and only ever lands in a path or an argv element; a removed seat is MOVED to <store>\\.removed\\<label>-<UTC stamp>, never
deleted; token and credential values are never returned, logged or put in an error text. Every outside effect (starting a process, listing
processes, the clock) is a constructor argument, so test-dashboard-settings.py drives it all with fakes.
"""
import base64
from contextlib import contextmanager
import glob
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")      # an EXISTING seat name (the Claude rotators accept this; no leading - (it would read as an option) or _ (the rotators ignore such a folder))
NEW_RE = re.compile(r"[A-Za-z]{1,32}")      # a name Settings CREATES: letters only, like SEAT_RE / valid_seat in usage-history.py, so the main page can switch it and reset Codex on it
EMAIL_OK = re.compile(r"[^\s@<>\"',;()]{1,64}@[^\s@<>\"',;()]{1,190}\.[A-Za-z]{2,}")
EMAIL_ANY = re.compile(r"[^\s@()<>\"',;]+@[^\s@()<>\"',;]+\.[A-Za-z]{2,}")
TOKEN_OK = re.compile(r"[A-Za-z0-9._~+/=-]{20,1000}")
STAMP_RE = re.compile(r"(?P<label>[A-Za-z0-9][A-Za-z0-9_-]{0,31})-(?P<ts>\d{8}T\d{6}Z)")
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
CHILD_FLAGS = 0x08000000 | 0x40 if os.name == "nt" else 0       # no console window, Idle CPU priority: only for a Settings used without the server (the server passes its own current flags: Below Normal under --serve, as Idle children crawl)
NEW_CONSOLE_BITS = 0x10 | 0x20                                                  # CREATE_NEW_CONSOLE | NORMAL_PRIORITY_CLASS: the visible window a login needs, at normal priority (a console started without a priority class inherits the server's Below Normal / Idle, and a person typing in it would crawl)
NEW_CONSOLE = NEW_CONSOLE_BITS if os.name == "nt" else 0
PROXY_HEALTH = "http://127.0.0.1:18484/__proxy/health"
CLAUDE_APP_PATH = re.compile(r"\\AnthropicClaude\\|\\WindowsApps\\Claude_", re.I)        # the desktop app's two install flavours (README: MSIX vs Squirrel)
TASKS = {                                                          # id -> (Windows task name, what the page calls it)
    "autorotate": ("Claude usage auto-rotate", "Rotate Claude seats automatically (every 5 min)"),
    "historysync": ("Claude app-history sync", "Copy CLI sessions into the Claude app's history (every 30 min)"),
    "keepalive": ("Claude app-seat keepalive", "Keep the Claude app seats' logins fresh (every 6 h)"),
    "codexkeepalive": ("Codex seat keepalive", "Keep the Codex logins fresh (every 4 min)"),
    "proxy": ("Claude rotate proxy", "Local rotate proxy (retries a limit-hit request on the next seat)"),
}
LATER = {"gemini": "Gemini", "grok": "xAI (Grok)", "kimi": "Kimi"}   # seat switching for these is designed, not built (issues #36, #38): every seat action naming one is refused


class Bad(Exception):
    """A refused request: its text is shown to the owner as is."""

    def __init__(self, text, code=400, info=False):
        Exception.__init__(self, text)
        self.text, self.code, self.info = text, code, info          # info: a refusal that is not a failure (nothing needed doing); the page shows it as a plain message


def scrub(text, keep_emails=False):
    """Output safe to show: no colour codes, tokens or (unless keep_emails) addresses."""
    t = ANSI.sub("", text or "")
    t = re.sub(r"sk-ant-[A-Za-z0-9_\-]+", "[redacted]", t)
    t = re.sub(r"(?i)bearer\s+\S+", "Bearer [redacted]", t)
    t = re.sub(r"[A-Za-z0-9_\-.+/=]{40,}", "[redacted]", t)
    return t if keep_emails else EMAIL_ANY.sub("[email]", t)


def move_seat(src, dst):
    # Both paths are in one store. A locked rename must fail without copying
    # part of the login or nesting it under an earlier backup.
    if os.path.lexists(dst):
        raise FileExistsError(dst)
    os.rename(src, dst)


def stamp(now):
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))


def jwt_email(tok):
    """The email of a JWT (never anything else), or ''. The same two claims as Decode-Email in codex-cli-account.ps1: `email`, else the profile claim's `email`."""
    try:
        p = tok.split(".")[1]
        c = json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))
        prof = c.get("https://api.openai.com/profile")
        for e in (c.get("email"), prof.get("email") if isinstance(prof, dict) else None):
            if isinstance(e, str) and e:
                return e
        return ""
    except (AttributeError, IndexError, ValueError):
        return ""


def codex_email(home):
    """The address of the login in a Codex home as it is now (the email claim of auth.json's id_token), or ''."""
    try:
        return jwt_email(read_json(os.path.join(home, "auth.json"))["tokens"]["id_token"])
    except (KeyError, TypeError):
        return ""


def read_json(path):
    try:
        with open(path, encoding="utf-8-sig") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def read_text(path):
    try:
        with open(path, encoding="utf-8-sig") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def write_atomic(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.tmp-%d" % (path, os.getpid())
    with open(tmp, "wb") as fh:
        fh.write(data if isinstance(data, bytes) else data.encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def real_popen(argv, **kw):
    return subprocess.Popen(argv, **kw)


def real_procs(flags=None):
    """[(image name lower-case, executable path)] of every process, from one fixed CIM query. `flags`: the creation flags for the query (the server's current ones)."""
    ps = ("Get-CimInstance Win32_Process | ForEach-Object { $_.Name + '|' + $_.ExecutablePath }")
    try:
        r = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True, timeout=45, creationflags=CHILD_FLAGS if flags is None else flags)
    except (OSError, subprocess.SubprocessError):
        raise Bad("Could not list the running programs, so nothing was changed.", 500)
    if r.returncode != 0:      # the query failed: whatever it printed is not a process list
        raise Bad("Could not list the running programs, so nothing was changed.", 500)
    rows = []
    for ln in r.stdout.decode("utf-8", "replace").splitlines():
        n, _, p = ln.partition("|")
        if n.strip():
            rows.append((n.strip().lower(), p.strip()))
    if not rows:      # a working system always has processes: an empty list would read as "nothing is running" and let a switch or an update go ahead
        raise Bad("Could not list the running programs, so nothing was changed.", 500)
    return rows


class Settings:
    def __init__(self, home=None, here=None, popen=real_popen, procs=real_procs, now=time.time, store=None, which=shutil.which, log=None, flags=None):
        self.home = home or os.path.expanduser("~")
        self.root = os.path.join(self.home, ".claude-cli-accounts")             # Claude CLI seats
        self.app_seats = os.path.join(self.home, ".claude-app-seats")           # Claude desktop-app seats
        self.codex = os.path.join(self.home, ".codex")
        self.homes = os.path.join(self.codex, "homes")                          # Codex seats
        self.here = here or HERE
        self.local_cfg = os.path.join(self.here, "rotator.local.json")
        self.popen, self.procs, self.now, self.store, self.which = popen, procs, now, store, which
        self.flags = flags or (lambda: CHILD_FLAGS)                             # the creation flags every child gets, read when it starts (the server's: they change once it raises its priority)
        if procs is real_procs:
            self.procs = lambda: real_procs(self.flags())
        self.log = log or (lambda msg: None)                                    # the dashboard's app log (usage-history.applog); a job writes one line at its start and one at its end, as Store.switch does
        self.busy = threading.Lock()
        self.jobs = {}
        self.jlock = threading.Lock()

    # ------------------------------------------------------------ Kimi
    def kimi_exe(self):
        """Kimi Code's executable: `kimi` on PATH, else its own bin folder (the installer does not always touch PATH); None when it is not installed."""
        kimi_home = os.environ.get("KIMI_CODE_HOME") or os.path.join(self.home, ".kimi-code")
        return self.which("kimi") or next((f for f in (os.path.join(kimi_home, "bin", "kimi.exe"), os.path.join(kimi_home, "bin", "kimi")) if os.path.isfile(f)), None)

    # ------------------------------------------------------------ paths and small readers
    def blob(self):
        b = getattr(self.store, "blob", None)
        return b if isinstance(b, dict) else {}

    def bprov(self, pid):
        return next((p for p in self.blob().get("providers", []) if p.get("id") == pid), {})

    def bacct(self, pid, label):
        return next((a for a in self.bprov(pid).get("accounts", []) if a.get("label") == label), {})

    def claude_labels(self):
        cli = {os.path.basename(d) for d in glob.glob(os.path.join(self.root, "*")) if os.path.isfile(os.path.join(d, "token.txt"))}
        app = {os.path.basename(d) for d in glob.glob(os.path.join(self.app_seats, "*")) if os.path.isfile(os.path.join(d, "config.json"))}
        ok = lambda s: {l for l in s if LABEL_RE.fullmatch(l)}
        return sorted(ok(cli | app)), ok(cli), ok(app)

    @staticmethod
    def ci(name, names):
        """`name` as it is stored in `names`, ignoring case (Windows folder names do), else None."""
        return next((x for x in sorted(names) if x.lower() == name.lower()), None)

    def claude_label(self, b):
        """The typed Claude seat name in its stored spelling: an app seat's first, then a CLI seat's, else as typed.
        Windows folder names ignore case, so `a` IS seat `A`; every Claude action uses this one spelling, so no action splits a seat in two."""
        l = self.label(b)
        _, cli, app = self.claude_labels()
        old = self.ci(l, app) or self.ci(l, cli)
        if old is None and not NEW_RE.fullmatch(l):
            raise Bad("A new seat name is 1 to 32 letters.")
        return old or l

    def codex_email(self, d):
        return codex_email(d)

    def codex_labels(self):
        return sorted(os.path.basename(d) for d in glob.glob(os.path.join(self.homes, "*")) if os.path.isfile(os.path.join(d, "auth.json")) and NEW_RE.fullmatch(os.path.basename(d)))

    def codex_homes(self):
        """Every saved Codex home, whatever its name: a folder under homes with an auth.json (not a dot folder). The duplicate checks compare logins across all of these, not only
        the letters-only names Settings creates."""
        return sorted(os.path.basename(d) for d in glob.glob(os.path.join(self.homes, "*")) if not os.path.basename(d).startswith(".") and os.path.isfile(os.path.join(d, "auth.json")))

    def codex_live_homes(self):
        """The saved Codex homes whose login is the account the live Codex sign-in (~/.codex/auth.json) belongs to; none when that login is unreadable or missing."""
        live = (self.codex_email(self.codex) or "").lower()
        return [o for o in self.codex_homes() if (self.codex_email(os.path.join(self.homes, o)) or "").lower() == live] if live else []

    def active_of(self, pid):
        """{role: label} of the seats in use: from the dashboard's own reading when it has one, else the rotators' pointer files."""
        a = dict(self.bprov(pid).get("inUse") or {})
        if pid == "claude":
            a.setdefault("cli", read_text(os.path.join(self.root, ".active")))
            a.setdefault("app", read_text(os.path.join(self.app_seats, ".active")))
        elif pid == "codex":
            a.setdefault("app", read_text(os.path.join(self.codex, ".active-account")))
        return {k: v for k, v in a.items() if v}

    def in_use(self, pid):
        """Lowercase labels of every seat in use: what the dashboard's last reading says AND what the rotators' pointer files say right now (a rotator may have switched since the
        reading was built). Used by the guards that refuse to remove or switch to a seat in use; compared without case, as Windows folder names are.
        The Claude app pointer drifts (it is only a fallback), so it counts only when the reading has no app seat; the CLI and Codex pointers always count. Codex also counts the
        home whose login is the account the live Codex sign-in belongs to, whatever the pointer says."""
        inuse = self.bprov(pid).get("inUse") or {}
        a = [v for v in inuse.values() if isinstance(v, str)]
        if pid == "claude":
            a.append(read_text(os.path.join(self.root, ".active")))
            if not (isinstance(inuse.get("app"), str) and inuse["app"].strip()):
                a.append(read_text(os.path.join(self.app_seats, ".active")))
        elif pid == "codex":
            a.append(read_text(os.path.join(self.codex, ".active-account")))
            a += self.codex_live_homes()                                              # an unreadable or missing live login adds nothing
        return {v.strip().lower() for v in a if v and v.strip()}

    def local_cfg_data(self, strict=False):
        """rotator.local.json as a dict. No file -> {}. A file that is not a JSON object: {} for reading, but `strict` (every writer) refuses, so a typo never makes a save drop the other keys."""
        d = read_json(self.local_cfg)
        if isinstance(d, dict):
            return d
        if strict and os.path.exists(self.local_cfg):
            raise Bad("rotator.local.json is not a valid JSON object, so nothing was changed. Fix that file (or move it aside), then try again.", 409)
        return {}

    def weight_of(self, pid, label, acct):
        w = ((self.local_cfg_data().get("seatWeights") or {}).get(pid) or {}).get(label)
        if isinstance(w, (int, float)) and not isinstance(w, bool):
            return w
        return acct.get("w") if isinstance(acct.get("w"), (int, float)) else 1

    def removed(self, stores):
        out = {}
        for d in stores:
            for p in glob.glob(os.path.join(d, ".removed", "*")):
                m = STAMP_RE.fullmatch(os.path.basename(p))
                if m and os.path.isdir(p):
                    e = out.setdefault(m.group(0), {"id": m.group(0), "label": m.group("label"), "ts": m.group("ts")})
        return sorted(out.values(), key=lambda e: e["ts"], reverse=True)

    # ------------------------------------------------------------ headroom
    def headroom(self, windows, now=None):
        """1 - the most used window, None when there is no reading or any window is capped (a capped seat is never offered)."""
        now = now or self.now()
        if self.capped(windows, now):
            return None
        used = []
        for w in windows or ():
            u = w.get("used")
            if not isinstance(u, (int, float)):
                continue
            if isinstance(w.get("reset"), (int, float)) and w["reset"] <= now:
                u = 0.0                                        # the window renewed since that reading
            used.append(u)
        return None if not used else round(1.0 - max(used), 4)

    def capped(self, windows, now=None):
        """Some window is used up and has not renewed: headroom() says None for that as well as for no reading, and the page tells the two apart."""
        now = now or self.now()
        for w in windows or ():
            expires = w.get("statusReset", w.get("reset"))
            if w.get("stat") == "rejected" and not (isinstance(expires, (int, float)) and expires <= now):
                return True
            if isinstance(w.get("reset"), (int, float)) and w["reset"] <= now:
                continue
            if isinstance(w.get("used"), (int, float)) and w["used"] >= 1.0:
                return True
        return False

    def pick_best(self, pid, role):
        """(label, headroom) of the usable seat with the most headroom, only when switching to it helps: the seat in use for `role` is capped, or has strictly less headroom.
        None when no other seat has a usable reading; raises Bad when no seat is marked in use, the seat in use is already the best, or it has no reading (a guess could move to a worse seat and restart the app).
        Codex can flag several seats in use (the pointer, the reading and the live login may disagree): none of them is offered as the target. When the live login names one of them, that
        seat is the one in use and the only one compared against (best must beat its headroom, or it must be capped); a flagged seat the live login does not name, a stale pointer, is ignored.
        Only when the live login is unknown is the flagged seat with the most room the one to beat (the pointer's seat, then the first, are the ones named when it has no reading).
        A seat flagged only by a stale pointer is still not a target, even when the live login is known: do_codex_switch refuses every seat in_use() names, the pointer included, so offering it would only fail."""
        seats = self.state_for(pid)["seats"]
        flagged = [s for s in seats if s["active"].get(role)]
        if not flagged:
            raise Bad("No seat is marked in use, so there is nothing to compare. Nothing was changed.")
        live = {l.lower() for l in self.codex_live_homes()} if pid == "codex" else set()
        pointer = (self.active_of(pid).get(role) or "").lower()
        live_cur = next((s for s in flagged if s["label"].lower() in live), None)
        cur = live_cur or next((s for s in flagged if s["label"].lower() == pointer), None) or flagged[0]
        if cur.get("headroom") is None and not cur.get("capped"):
            raise Bad("The seat in use has no usage reading right now, so the dashboard can't tell whether another seat is better. Nothing was changed.")
        best = None
        for s in seats:
            if s["active"].get(role) or (role in (s.get("roles") or {}) and not s["roles"][role]):
                continue
            h = s.get("headroom")
            if h is not None and (best is None or h > best[1]):
                best = (s["label"], h)
        if live_cur is not None:      # the live login is what is in use: compare against that seat, whatever the other flags say
            top = live_cur if live_cur.get("headroom") is not None else None      # a capped seat has no headroom: any usable seat beats it
        else:
            top = max((s for s in flagged if s.get("headroom") is not None), key=lambda s: (s["headroom"], s is cur), default=None)      # the flagged seat with the most room (cur on a tie)
        if best and top is not None and best[1] <= top["headroom"]:
            raise Bad("Seat %s, the one in use, already has the most room left. Nothing was changed." % top["label"], info=True)
        return best

    # ------------------------------------------------------------ seat listing
    def state_for(self, pid):
        if pid == "claude":
            return self.claude_state()
        return self.codex_state()

    def claude_state(self):
        labels, cli, app = self.claude_labels()
        act, seats = self.active_of("claude"), []
        for l in labels:
            a = self.bacct("claude", l)
            windows = (a.get("windows") or []) + (a.get("statusCaps") or [])
            em = read_text(os.path.join(self.root, l, "email.txt")) or read_text(os.path.join(self.app_seats, l, "email.txt")) or a.get("email") or ""
            seats.append({"label": l, "email": em, "plan": "", "weight": self.weight_of("claude", l, a),
                          "roles": {"cli": l in cli, "app": l in app}, "active": {"cli": act.get("cli") == l, "app": act.get("app") == l},
                          "headroom": self.headroom(windows), "capped": self.capped(windows), "health": {"ok": a.get("ok", True), "note": a.get("note", "")}})
        can = ["cli.add", "app.capture", "email", "weight", "remove", "best"]
        for n, f in (("cli.switch", "claude-cli-account.ps1"), ("app.switch", "claude-app-rotator.ps1")):
            if os.path.isfile(os.path.join(self.here, f)):
                can.append(n)
        return {"id": "claude", "name": "Claude", "kind": "claude", "seats": seats, "removed": self.removed([self.root, self.app_seats]), "can": can,
                "how": "CLI seats use a long-lived token; app seats are the desktop app's own login. Both are listed under one label."}

    def codex_state(self):
        seats, in_use = [], self.in_use("codex")      # a seat is in use exactly when the guards (remove, switch) say so: the reading, the pointer and the live sign-in's home all count
        for l in self.codex_labels():
            a = self.bacct("codex", l)
            seats.append({"label": l, "email": self.codex_email(os.path.join(self.homes, l)),
                          "plan": a.get("plan") or "", "weight": self.weight_of("codex", l, a), "active": {"app": l.lower() in in_use},
                          "headroom": self.headroom(a.get("windows")), "capped": self.capped(a.get("windows")), "health": {"ok": a.get("ok", True), "note": a.get("note", "")}})
        can = ["add", "weight", "remove", "best"] + (["switch"] if os.path.isfile(os.path.join(self.here, "codex-app-rotator.ps1")) else [])
        return {"id": "codex", "name": "Codex", "kind": "codex", "seats": seats, "removed": self.removed([self.homes]), "can": can,
                "how": "The Codex CLI and app share one login, so a switch closes and reopens the Codex app."}

    def state(self):
        provs = []
        for pid in ("claude", "codex"):
            provs.append(self.state_for(pid))
        for pid, name in LATER.items():      # a tab each, with no seats and no sign-in status: only Kimi's sign-in button, when it is installed
            provs.append({"id": pid, "name": name, "kind": "later", "seats": [], "removed": [], "can": [], "signin": pid == "kimi" and self.kimi_exe() is not None})
        provs.append({"id": "muse", "name": "Muse (Meta)", "kind": "unsupported", "seats": [], "removed": [], "can": [],
                      "how": "Seats can't be switched for Muse: the dashboard only reads its login, to show the account's address. To sign in or change account, press the button below.",
                      "signin": self.which("muse") is not None})
        return {"providers": provs}

    # ------------------------------------------------------------ automation
    def quick(self, argv, timeout=30):
        """One short system command (schtasks, ...) -> (exit code, scrubbed text). A fixed argv; killed if it hangs."""
        try:
            p = self.popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=self.flags())
            out, _ = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            return 124, "timed out"
        except (OSError, subprocess.SubprocessError) as e:
            return 127, "could not run: %s" % type(e).__name__
        return p.returncode, scrub((out or b"").decode("utf-8", "replace"))

    def task_state(self, name):
        rc, out = self.quick(["schtasks", "/Query", "/TN", name, "/FO", "CSV", "/NH"], 20)
        if rc != 0:
            return "missing"
        m = re.findall(r'"([^"]*)"', out.splitlines()[0] if out.strip() else "")
        return (m[-1] if m else "unknown").lower()

    def proxy_health(self):
        try:
            with urllib.request.urlopen(PROXY_HEALTH, timeout=2) as r:
                j = json.loads(r.read(4096))
            return {"up": True, "ok": bool(j.get("ok"))}
        except (OSError, ValueError, AttributeError):
            return {"up": False, "ok": False}

    def tail(self, path, n=6):
        try:
            with open(path, "rb") as fh:
                fh.seek(0, 2)
                fh.seek(max(0, fh.tell() - 4000))
                lines = fh.read().decode("utf-8", "replace").splitlines()
        except OSError:
            return []
        return [scrub(x)[:240] for x in lines[-n:] if x.strip()]

    def automation(self):
        tasks = [{"id": k, "name": v[1], "state": self.task_state(v[0])} for k, v in TASKS.items()]
        return {"tasks": tasks, "autoResume": not os.path.exists(os.path.join(self.root, ".auto-resume-off")), "proxy": self.proxy_health(), "update": self.update_info(),
                "keepaliveLog": self.tail(os.path.join(self.app_seats, ".keepalive-log.txt")),
                "codexKeepaliveLog": self.tail(os.path.join(self.codex, "rotator-state", "keepalive.log"))}

    def update_info(self):
        """The dashboard's update state for the Updates section (the store knows the drift file and the installer); None when the store has none (a bare Settings)."""
        f = getattr(self.store, "update_info", None)
        try:
            info = f() if callable(f) else None
        except Exception:    # shortcut: the section then says "not available" instead of the whole Automation view failing
            return None
        return info if isinstance(info, dict) else None

    # ------------------------------------------------------------ jobs and locks
    def enter(self):
        """The action lock (and the store's own, when it has one) -> release function. 409 when something else is running."""
        if not self.busy.acquire(blocking=False):
            raise Bad("Another settings action is still running. Wait for it to finish.", 409)
        lk = getattr(self.store, "refreshing", None)
        if lk is not None and hasattr(lk, "acquire") and not lk.acquire(blocking=False):
            self.busy.release()
            raise Bad("A refresh or switch is running. Try again in a minute.", 409)
        running = getattr(self.store, "refresh_running", None)
        if lk is not None and callable(running) and running():     # a provider refresh holds only its own lock, not `refreshing`
            lk.release()
            self.busy.release()
            raise Bad("A refresh or switch is running. Try again in a minute.", 409)

        def release():
            if lk is not None and hasattr(lk, "release"):
                lk.release()
            self.busy.release()
        return release

    def rebuild(self):
        try:
            with self.store.lock:
                self.store.rebuild(self.now())
        except Exception:    # shortcut: the page re-reads on its own 5-minute tick; a store without rebuild() is fine
            pass

    def job(self, title, argv, release, env=None, cleanup=None, on_fail=None):
        """Run argv in the background (never killed: a rotator killed mid-switch can leave a login moved aside), with the lock held until it ends.
        `on_fail`, when given, runs if the command did not succeed (before the page is rebuilt and the lock let go); the text it returns is added to the job's text."""
        j = {"id": uuid.uuid4().hex[:12], "title": title, "state": "running", "started": int(self.now()), "text": "Running...", "tail": []}
        with self.jlock:
            self.jobs[j["id"]] = j
            for k in list(self.jobs)[:-20]:
                self.jobs.pop(k, None)

        def run():
            rc, out = None, ""
            try:
                p = self.popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=self.flags(), env=env)
                try:
                    self.log("settings: %s -> started (pid %s)" % (title, p.pid))
                except Exception:
                    pass
                # The relaunched app can inherit stdout. Wait for the rotator itself, never
                # for a descendant to close the pipe. Keep draining without retaining its output.
                chunks, done = [], threading.Event()

                def drain():
                    try:
                        with p.stdout as pipe:
                            while chunk := pipe.read1(65536):
                                if not done.is_set():
                                    chunks.append(chunk)
                    except (OSError, ValueError):
                        pass

                reader = threading.Thread(target=drain, daemon=True)
                reader.start()
                rc = p.wait()
                reader.join(1)
                done.set()
                out = b"".join(chunks).decode("utf-8", "replace")
                chunks.clear()
            except (OSError, subprocess.SubprocessError) as e:
                out = "could not run: %s" % type(e).__name__
            finally:
                try:
                    if cleanup:
                        cleanup()
                finally:
                    lines = [x.rstrip()[:300] for x in scrub(out).splitlines() if x.strip()]
                    last = next((x for x in reversed(lines) if not x[:1].isspace()), lines[-1] if lines else "").strip()
                    j["tail"] = lines[-40:]
                    j["text"] = ("Done" if rc == 0 else "Failed (exit %s)" % rc) + (": " + last[:200] if last else ".")
                    if rc != 0 and on_fail:
                        try:
                            j["text"] += " " + str(on_fail() or "")
                        except Exception:    # shortcut: the failure text above stands; a callback that fails must not hold the lock
                            pass
                    try:
                        self.rebuild()
                        release()
                    finally:
                        j["ended"] = int(self.now())
                        j["state"] = "ok" if rc == 0 else "error"      # last: the page treats anything but "running" as finished and may start the next action at once, so the lock must be free by now
                        try:
                            self.log("settings: %s -> %s" % (title, j["text"]))   # after the lock is let go: a failing log call cannot hold it
                        except Exception:
                            pass
        threading.Thread(target=run, daemon=True).start()
        return {"outcome": "running", "text": "%s started." % title, "job": j["id"]}

    def get_job(self, jid):
        with self.jlock:
            j = self.jobs.get(jid)
        if not j:
            raise Bad("Unknown job.", 404)
        return dict(j)

    def ps(self, name, *a):
        return ["pwsh", "-NoProfile", "-File", os.path.join(self.here, name)] + list(a)

    def need(self, name):
        if not os.path.isfile(os.path.join(self.here, name)):
            raise Bad("%s is not next to the dashboard, so this can't run." % name, 404)

    # ------------------------------------------------------------ actions
    def label(self, b, key="label"):
        v = b.get(key)
        if not isinstance(v, str) or not LABEL_RE.fullmatch(v):
            raise Bad("A seat name is 1 to 32 letters, digits, - or _.")
        return v

    def act(self, b):
        a = b.get("action")
        p = b.get("provider")
        if isinstance(p, str) and p in LATER and a != "cred.signin":        # before any dispatch, whatever the action is called (a stale page may still send cred.switch)
            raise Bad("Seat switching for %s isn't available yet." % LATER[p])
        fn = getattr(self, "do_" + re.sub(r"[^a-z]", "_", a), None) if isinstance(a, str) and re.fullmatch(r"[a-z.]{3,40}", a) else None
        if fn is None:
            raise Bad("Unknown action.", 404)
        return fn(b)

    def sync(self, fn):
        """A quick action: lock, run, unlock."""
        release = self.enter()
        try:
            return fn()
        finally:
            release()

    def job_of(self, title, argv, env=None, cleanup=None, on_fail=None):
        release = self.enter()
        try:
            return self.job(title, argv, release, env, cleanup, on_fail)
        except BaseException:
            release()
            raise

    def console(self, argv, env=None):
        try:
            self.popen(argv, env=env, creationflags=NEW_CONSOLE)
        except (OSError, subprocess.SubprocessError) as e:
            raise Bad("Could not open the window: %s." % type(e).__name__, 500)

    # --- Claude
    def do_claude_cli_add(self, b):
        l = self.claude_label(b)
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_OAUTH_TOKEN"}
        self.console(["cmd.exe", "/k", "claude setup-token"], env)
        return {"outcome": "ok", "text": "A window opened. Sign in to the account there, copy the token it prints, and paste it below. Seat name: %s." % l}

    def do_claude_cli_import(self, b):
        l, tok = self.claude_label(b), b.get("token")
        if not isinstance(tok, str) or not TOKEN_OK.fullmatch(tok.strip()):
            raise Bad("That doesn't look like a token from `claude setup-token`. Paste only the token.")
        self.need("claude-cli-account.ps1")
        d = tempfile.mkdtemp(prefix="seat-import-")
        f = os.path.join(d, "token.txt")
        try:
            with open(f, "w", encoding="utf-8", newline="") as fh:
                fh.write(tok.strip())
            argv = self.ps("claude-cli-account.ps1", "--import", l, f) + (["--replace"] if b.get("replace") is True else [])
            return self.job_of("Save Claude token for seat %s" % l, argv, cleanup=lambda: shutil.rmtree(d, ignore_errors=True))
        except BaseException:
            shutil.rmtree(d, ignore_errors=True)
            raise

    def do_claude_cli_switch(self, b):
        l = self.ci(self.label(b), self.claude_labels()[1])
        if not l:
            raise Bad("Seat %s has no CLI token." % self.label(b))
        self.need("claude-cli-account.ps1")
        return self.job_of("Switch Claude CLI to %s" % l, self.ps("claude-cli-account.ps1", "--switch", l, "--no-usage"))

    def do_claude_cli_best(self, b):
        self.need("claude-cli-account.ps1")
        # Resolve-Target treats the keyword as a literal seat when this path exists.
        if os.path.lexists(os.path.join(self.root, "best")) or self.ci("best", self.claude_labels()[1]):
            raise Bad("A Claude CLI seat is named best. Choose a CLI seat explicitly instead.")
        return self.job_of("Switch Claude CLI to the seat with most headroom", self.ps("claude-cli-account.ps1", "--switch", "best", "--no-usage"))

    def claude_app_running(self):
        return any(n == "claude.exe" and CLAUDE_APP_PATH.search(p) for n, p in self.procs())

    def do_claude_app_capture(self, b):
        l = self.claude_label(b)
        self.need("claude-app-rotator.ps1")
        replace = self.ci(l, self.claude_labels()[2]) is not None     # an app login under this name in any spelling: the rotator overwrites it with no backup
        if replace and b.get("replace") is not True:
            raise Bad("Seat %s already has a saved app login. Tick Replace to overwrite it (the old one is moved to Removed seats first)." % l)
        if self.claude_app_running():
            raise Bad("The Claude app is running. Sign in to the account in the app, then quit the app completely (also from the system tray) and try again.", 409)
        release = self.enter()
        rid = None
        try:
            if replace:
                # Release before launching the rotator. Its capture takes this same lock.
                with self.seat_write("claude", l):
                    rid = self.move_out([(self.app_seats, l)], check_only=[(self.root, l)])
            r = self.job("Save the Claude app login as seat %s" % l, self.ps("claude-app-rotator.ps1", "--capture", l), release, on_fail=(lambda: self.put_back_app(l, rid)) if replace else None)
        except BaseException as e:
            said = ""
            try:
                if rid:                                     # the job never started (or failed at once): the old login goes back before the lock is given up
                    said = self.put_back_app(l, rid)
            finally:
                release()                                   # whatever the put-back raises, the lock is given back
            if said and isinstance(e, Exception):           # the owner is told where the old login is, whatever the refusal was
                if isinstance(e, Bad):
                    raise Bad("%s %s" % (e.text, said), e.code, e.info) from e
                raise Bad("Could not start the capture (%s). %s" % (type(e).__name__, said), 500) from e
            raise
        return dict(r, text=r["text"] + " The old login of seat %s was moved to Removed seats first." % l) if replace else r

    def put_back_app(self, l, rid):
        """A Replace capture that failed: the old app login (moved to Removed seats before the capture) goes back to its seat, unless something is there now -> the sentence for the job's text."""
        src, dst = os.path.join(self.app_seats, ".removed", rid), os.path.join(self.app_seats, l)
        try:
            with self.seat_write("claude", l):
                if not os.path.exists(dst):
                    move_seat(src, dst)
                    return "The old login of seat %s was put back." % l
                return "Seat %s has a partial app login folder now; remove it, then restore the old login from Removed seats." % l
        except (OSError, Bad):
            pass
        return "The old login of seat %s is in Removed seats; restore it there." % l

    def do_claude_app_switch(self, b):
        l = self.ci(self.label(b), self.claude_labels()[2])
        if not l:
            raise Bad("Seat %s has no saved app login." % self.label(b))
        self.need("claude-app-rotator.ps1")
        return self.job_of("Switch the Claude app to %s" % l, self.ps("claude-app-rotator.ps1", "--switch", l, "--relaunch"))

    def do_claude_app_best(self, b):
        best = self.pick_best("claude", "app")
        if not best:
            raise Bad("No other app seat has a usable reading right now.")
        return self.do_claude_app_switch({"label": best[0]})

    # --- Codex
    def do_codex_add(self, b):
        l = self.label(b)
        if not NEW_RE.fullmatch(l):
            raise Bad("A new seat name is 1 to 32 letters.")
        d = os.path.join(self.homes, ".pending", l)          # signed in here, and moved into homes/<label> only once Check has validated it: the review tools take any homes\<n>\auth.json as a live seat
        if os.path.exists(os.path.join(self.homes, l)):
            raise Bad("Codex seat %s already exists. Pick a new name (logging in over an existing seat overwrites its login)." % l)
        if os.path.isfile(os.path.join(d, "auth.json")) and self.codex_email(d):          # a readable sign-in never checked: never logged over. An unreadable one (Check login says "sign in again") gets the window reopened on it
            return {"outcome": "ok", "text": "A sign-in for %s was already finished. Press 'Check login' to add it." % l}
        os.makedirs(d, exist_ok=True)                              # a sign-in window that was closed early left an empty folder: the window just opens on it again
        self.console(["cmd.exe", "/k", "codex login"], dict(os.environ, CODEX_HOME=d))
        return {"outcome": "ok", "text": "A window opened. Sign in to the new account there, then press 'Check login' here. Use an account that is not already a seat."}

    def do_codex_check(self, b):
        l = self.label(b)
        pend, live = os.path.join(self.homes, ".pending", l), os.path.join(self.homes, l)
        auth = os.path.join(pend, "auth.json")
        if not os.path.isfile(auth):
            raise Bad("No login was saved for %s yet. Finish the sign-in in the window first." % l, 409)
        em = self.codex_email(pend)
        if not em:
            raise Bad("Could not read which account that login is for, so it was not added (it could be a second login of an account that is already a seat). Nothing was changed; sign in again, then press Check login.", 409)

        def go():                                           # the folder moves run under the same lock as Remove, Restore and a switch
            other = next((o for o in self.codex_homes() if self.codex_email(os.path.join(self.homes, o)).lower() == em.lower()), None)
            if other:
                self.move_out([(self.homes, l)], ".pending")
                raise Bad("That account is already seat %s. The new copy was moved to Removed seats (a second login can sign the first out); use seat %s. "
                          "If seat %s stops working, remove it, then restore the new copy from Removed seats." % (other, other, other))
            if os.path.exists(live):
                raise Bad("Codex seat %s already exists. Pick a new name." % l, 409)
            try:
                move_seat(pend, live)
            except OSError as e:
                raise Bad("Could not save the login (%s); is the sign-in window still using it? Nothing was changed." % type(e).__name__, 500)
            return {"outcome": "ok", "text": "Codex seat %s is ready." % l}
        return self.sync_seat("codex", l, go)

    def do_codex_switch(self, b):
        l = self.label(b)
        if l not in self.codex_labels():
            raise Bad("Codex seat %s has no saved login." % l)
        if l.lower() in self.in_use("codex"):
            raise Bad("Seat %s is already in use." % l)
        self.need("codex-app-rotator.ps1")
        return self.job_of("Switch Codex to %s" % l, self.ps("codex-app-rotator.ps1", "--switch", l))

    def do_codex_best(self, b):
        best = self.pick_best("codex", "app")
        if not best:
            raise Bad("No other Codex seat has a usable reading right now.")
        return self.do_codex_switch({"label": best[0]})

    # --- sign-in windows
    def do_cred_signin(self, b):
        if b.get("provider") != "kimi":
            raise Bad("There is no sign-in window to open for that program.", 404)
        exe = self.kimi_exe()
        if not exe:
            raise Bad("Kimi is not installed on this PC.", 404)
        self.console(["cmd.exe", "/k", exe])
        return {"outcome": "ok", "text": "A window opened running Kimi. Sign in there; its sign-in state shows on the main dashboard."}

    def do_muse_login(self, b):
        exe = self.which("muse")
        if not exe:
            raise Bad("Muse is not installed on this PC.", 404)
        self.console(["cmd.exe", "/k", exe, "login"])
        return {"outcome": "ok", "text": "A window opened running muse login. Sign in there, then press Refresh on the Muse tab."}

    # --- shared by providers
    def do_best(self, b):
        fn = {"claude": self.do_claude_cli_best, "codex": self.do_codex_best}.get(b.get("provider"))
        if fn is None:
            raise Bad("Unknown provider.", 404)
        return fn(b)

    def do_set_email(self, b):
        pid, em = b.get("provider"), b.get("email")
        l = self.claude_label(b) if pid == "claude" else self.label(b)
        if not isinstance(em, str) or not (em == "" or (len(em) <= 254 and EMAIL_OK.fullmatch(em))):
            raise Bad("That is not an email address.")
        ok = {"outcome": "ok", "text": "Saved the address for seat %s." % l}

        def claude():
            lab, cli, app = self.claude_labels()
            if not self.ci(l, lab):
                raise Bad("There is no Claude seat %s." % l)
            f = os.path.join(self.root, self.ci(l, cli), "email.txt") if self.ci(l, cli) else os.path.join(self.app_seats, self.ci(l, app), "email.txt")
            if em:
                write_atomic(f, em + "\n")
            elif os.path.exists(f):
                os.remove(f)
            return ok

        if pid == "claude":
            return self.sync(claude)
        raise Bad("Codex shows the address its own login gives.")

    def do_set_weight(self, b):
        pid, w = b.get("provider"), b.get("weight")
        l = self.claude_label(b) if pid == "claude" else self.label(b)
        if pid not in ("claude", "codex"):
            raise Bad("Unknown provider.", 404)
        if w is not None and (isinstance(w, bool) or not isinstance(w, (int, float)) or not math.isfinite(w) or not 0 <= w <= 100):
            raise Bad("A weight is a number from 0 to 100 (how many regular seats this one counts as).")

        def go():
            cfg = self.local_cfg_data(strict=True)
            if not isinstance(cfg.get("seatWeights"), dict):
                cfg["seatWeights"] = {}
            p = cfg["seatWeights"].setdefault(pid, {})
            if w is None:
                p.pop(l, None)
            else:
                p[l] = w
            write_atomic(self.local_cfg, json.dumps(cfg, indent=2) + "\n")
            return {"outcome": "ok", "text": "Seat %s now counts as %s regular seat(s). The dashboard picks it up on its next update." % (l, "1" if w is None else "%g" % w)}
        return self.sync(go)

    @contextmanager
    def seat_write(self, pid, label):
        """Match the app rotator's Enter-SeatLock and the Codex keepalive's account_lock.
        Settings is already locked. Never wait for a second lock or steal a stale one."""
        path = (os.path.join(self.app_seats, ".seat-write.lock") if pid == "claude" else
                os.path.join(self.codex, ".rotator-locks", label + ".lock"))
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_TEMPORARY", 0))
        except OSError as e:
            raise Bad("Could not lock seat %s. A switch or keepalive may be running. Try again shortly." % label, 409) from e
        try:
            if pid == "codex":
                os.write(fd, ("%d %.0f\n" % (os.getpid(), time.time())).encode())
            yield
        finally:
            os.close(fd)
            if not hasattr(os, "O_TEMPORARY"):
                os.unlink(path)

    def sync_seat(self, pid, label, fn):
        def guarded():
            with self.seat_write(pid, label):
                return fn()
        return self.sync(guarded)

    def move_out(self, pairs, sub="", *, check_only=()):
        """[(store folder, label)] -> moved to <store>\\.removed\\<label>-<stamp>; undone if one move fails. Never deletes. `sub`: the seat's folder is <store>/<sub>/<label> (a sign-in not saved as a seat yet)."""
        done, ts = [], stamp(self.now())
        # Restore groups the app and CLI folders by label and second. Refuse
        # collisions in either store even when only one side exists today.
        if any(os.path.lexists(os.path.join(store, ".removed", "%s-%s" % (l, ts))) for store, l in (*pairs, *check_only)):
            raise Bad("A backup already exists for this timestamp. Try again in a second.", 409)
        try:
            for store, l in pairs:
                src = os.path.join(store, sub, l)
                if os.path.isdir(src):
                    dst = os.path.join(store, ".removed", "%s-%s" % (l, ts))
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    move_seat(src, dst)
                    done.append((src, dst))
        except OSError as e:
            stuck = []
            for src, dst in reversed(done):
                try:
                    move_seat(dst, src)
                except OSError:
                    stuck.append("Seat %s's folder in %s was moved to Removed seats (%s) but could not be moved back; restore it there." % (os.path.basename(src), os.path.dirname(src), os.path.basename(dst)))
            if stuck:
                raise Bad("Could not move it (%s). %s" % (type(e).__name__, " ".join(stuck)), 500)
            raise Bad("Could not move it (%s); is something still using that seat? Nothing was changed." % type(e).__name__, 500)
        return "%s-%s" % (pairs[0][1], ts)

    def do_remove(self, b):
        pid = b.get("provider")
        l = self.claude_label(b) if pid == "claude" else self.label(b)
        in_use_msg = "Seat %s is the one in use. Switch to another seat first." % l
        if pid == "claude":
            lab, cli, app = self.claude_labels()
            if not self.ci(l, lab):
                raise Bad("There is no Claude seat %s." % l)
            if l.lower() in self.in_use("claude"):    # `a` in use is seat `A` in use
                raise Bad(in_use_msg)
            pairs = [(self.app_seats, self.ci(l, app) or l), (self.root, self.ci(l, cli) or l)]       # the app seat first: it is the one most likely to be locked
        elif pid == "codex":
            if l not in self.codex_labels():
                raise Bad("There is no Codex seat %s." % l)
            if l.lower() in self.in_use("codex"):
                raise Bad(in_use_msg)
            pairs = [(self.homes, l)]
        else:
            raise Bad("Unknown provider.", 404)

        def go():                                           # the early check above is only a fast answer: a switch may have made the seat the one in use while this waited for the lock
            if l.lower() in self.in_use(pid):
                raise Bad(in_use_msg)
            return {"outcome": "ok", "text": "Moved seat %s to Removed seats (nothing was deleted). You can restore it there." % l, "id": self.move_out(pairs)}
        return self.sync_seat(pid, l, go)

    def stores_of(self, pid):
        return {"claude": [self.root, self.app_seats], "codex": [self.homes]}.get(pid)

    def do_restore(self, b):
        pid, rid = b.get("provider"), b.get("id")
        stores = self.stores_of(pid)
        m = STAMP_RE.fullmatch(rid) if isinstance(rid, str) else None
        if stores is None or not m:
            raise Bad("Unknown removed seat.", 404)
        l = m.group("label")
        have = [s for s in stores if os.path.isdir(os.path.join(s, ".removed", rid))]
        if not have:
            raise Bad("That removed seat is gone.", 404)
        taken = "There is already a seat %s. Remove or rename it first, then restore." % l

        def verify():
            if any(os.path.exists(os.path.join(s, l)) for s in have):
                raise Bad(taken, 409)
            if pid == "codex":                                      # the same account check as Check login: a rejected duplicate must not re-enter the review pool this way
                em = self.codex_email(os.path.join(self.homes, ".removed", rid))
                if not em:
                    raise Bad("Could not read which account that login is for, so it was not restored (it could be a second login of an account that is already a seat). Nothing was changed.", 409)
                other = next((o for o in self.codex_homes() if self.codex_email(os.path.join(self.homes, o)).lower() == em.lower()), None)
                if other:
                    raise Bad("That login is the same account as seat %s, so it was not restored (a second login can sign the first out)." % other, 409)
        verify()

        def go():
            verify()                                                # again under the lock: a seat may have been added since the answer above (a move onto an existing folder would nest inside it)
            done = []
            try:
                for s in have:
                    dst = os.path.join(s, l)
                    if os.path.exists(dst):                         # and right before each move
                        raise FileExistsError(dst)
                    move_seat(os.path.join(s, ".removed", rid), dst)
                    done.append(s)
            except OSError as e:
                stuck = []
                for s in reversed(done):
                    try:
                        move_seat(os.path.join(s, l), os.path.join(s, ".removed", rid))
                    except OSError:
                        stuck.append("Seat %s's folder in %s was restored but could not be moved back to Removed seats (%s); check both places." % (l, s, rid))
                if stuck:
                    raise Bad("Could not restore it (%s). %s" % (type(e).__name__, " ".join(stuck)), 500)
                if isinstance(e, FileExistsError):
                    raise Bad(taken, 409)
                raise Bad("Could not restore it (%s). Nothing was changed." % type(e).__name__, 500)
            return {"outcome": "ok", "text": "Restored seat %s." % l}
        return self.sync_seat(pid, l, go)

    # --- automation
    def do_keepalive_status(self, b):
        self.need("claude-app-seat-keepalive.ps1")
        return self.job_of("Claude app-seat keepalive status", self.ps("claude-app-seat-keepalive.ps1", "-Status"))

    def do_task_set(self, b):
        t, en = TASKS.get(b.get("task")), b.get("enabled")
        if t is None or not isinstance(en, bool):
            raise Bad("Unknown task.", 404)
        def change():
            stop_proxy = b["task"] == "proxy" and not en
            if stop_proxy and b.get("confirmed") is not True:
                raise Bad("Confirm that proxied terminals will lose their API connection.")
            rc, out = self.quick(["schtasks", "/Change", "/TN", t[0], "/ENABLE" if en else "/DISABLE"])
            if rc == 0 and stop_proxy:
                end_rc, detail = self.quick(["schtasks", "/End", "/TN", t[0]])
                if end_rc or self.proxy_health()["up"]:
                    raise Bad("The task is disabled, but the proxy may still be running. " + (detail.strip()[:160] if end_rc else "The proxy still responds."), 409)
            return rc, out

        rc, out = self.sync(change)
        return {"outcome": "ok" if rc == 0 else "error", "text": ("%s is now %s." % (t[1], "on" if en else "off")) if rc == 0 else "Windows refused (exit %s): %s" % (rc, out.strip()[:160])}

    def do_update_auto(self, b):
        en = b.get("enabled")
        if not isinstance(en, bool):
            raise Bad("Say on or off.")

        def go():
            cfg = self.local_cfg_data(strict=True)
            cfg["autoUpdate"] = en                                    # every other key stays as it is
            write_atomic(self.local_cfg, json.dumps(cfg, indent=2) + "\n")
            return {"outcome": "ok", "text": "Automatic updates are %s." % ("on" if en else "off. The dashboard will offer Update now instead")}
        return self.sync(go)

    def do_update_check(self, b):
        check = getattr(self.store, "drift_check", None)
        if not callable(check):
            raise Bad("The update check is not available here.", 404)
        before = (self.update_info() or {}).get("checked")

        def go():
            check(self.now(), force=True, fetch=True)
            self.rebuild()
            i = self.update_info() or {}
            if i.get("checkFailed"):
                return {"outcome": "error", "text": "The update check failed: %s. It runs again by itself within about 30 minutes." % i.get("fetchError")}
            if not i.get("checked") or i.get("checked") == before:
                return {"outcome": "error", "text": "The check did not finish (GitHub could not be reached, or the check is missing). Try again in a minute."}
            if i.get("fetchFailed"):      # the compare ran, but against the clone as the last fetch left it: that is not "up to date with GitHub"
                f, at, why = i.get("fetched"), i.get("fetchFailedAt"), i.get("fetchError")
                return {"outcome": "error", "text": "The last attempt to reach GitHub%s failed%s; compared with the local copy%s." % (
                    time.strftime(" (%b %d, %H:%M)", time.localtime(at)) if at else "", ": " + why if why else "", time.strftime(" from %b %d, %H:%M", time.localtime(f)) if f else "")}
            n = len(i.get("differing") or [])
            return {"outcome": "ok", "text": ("%d file%s differ from GitHub. Press Update now to install %s." % (n, "" if n == 1 else "s", "it" if n == 1 else "them")) if n else "Up to date with GitHub."}
        return self.sync(go)

    def do_proxy_restart(self, b):
        def go():
            if b.get("confirmed") is not True:
                raise Bad("Confirm the interruption to proxied terminals.")
            name = TASKS["proxy"][0]
            state = self.task_state(name)
            if state not in ("ready", "running"):
                raise Bad("The proxy task must be enabled and ready or running before restart.", 409)
            if state == "running":
                rc, out = self.quick(["schtasks", "/End", "/TN", name])
                if rc:
                    raise Bad("Could not stop the proxy. " + out.strip()[:160], 409)
            return self.quick(["schtasks", "/Run", "/TN", name])
        rc, out = self.sync(go)
        return {"outcome": "ok" if rc == 0 else "error", "text": "Restarted the rotate proxy." if rc == 0 else "Could not start it (exit %s): %s" % (rc, out.strip()[:160])}

    def do_auto_resume(self, b):
        en = b.get("enabled")
        if not isinstance(en, bool):
            raise Bad("Say on or off.")
        f = os.path.join(self.root, ".auto-resume-off")

        def go():
            if en and os.path.exists(f):
                os.remove(f)
            elif not en:
                write_atomic(f, "off by the dashboard's Settings page\n")
            return {"outcome": "ok", "text": "Auto-resume is %s." % ("on" if en else "off")}
        return self.sync(go)

    # ------------------------------------------------------------ dispatch (what the HTTP layer calls)
    def handle(self, method, path, query, body):
        """-> (HTTP code, JSON-able). Raises nothing: a refusal is {"outcome": "error", "text": ...}."""
        try:
            if method == "GET" and path == "/api/settings/seats":
                return 200, self.state()
            if method == "GET" and path == "/api/settings/automation":
                return 200, self.automation()
            if method == "GET" and path == "/api/settings/update":
                return 200, {"update": self.update_info()}
            if method == "GET" and path == "/api/settings/job":
                return 200, self.get_job(query.get("id", ""))
            if method == "POST" and path == "/api/settings/action":
                if not isinstance(body, dict):
                    raise Bad("Bad request.")
                res = self.act(body)
                return (202 if res.get("outcome") == "running" else 200), res
            return 404, {"outcome": "error", "text": "Not found."}
        except Bad as e:
            return e.code, dict({"outcome": "error", "text": e.text}, **({"info": True} if e.info else {}))
        except Exception as e:   # shortcut: one broad catch so a bug is a message on the page, not a dropped connection
            return 500, {"outcome": "error", "text": "That did not work: %s." % type(e).__name__}


_default = {}


def owns(path):
    return path == "/settings.js" or path.startswith("/api/settings/")


def serve(h, method, store=None, log=None, flags=None):
    """Answer one request on the dashboard's handler `h` (its Host check already passed). Needs h.send(code, body, ctype) and h.js(code, obj). `log`: the app-log function.
    `flags`: a function giving the server's current child creation flags."""
    path, _, qs = h.path.partition("?")
    if method == "GET" and path == "/settings.js":
        try:
            with open(os.path.join(HERE, "settings.js"), "rb") as fh:
                return h.send(200, fh.read(), "text/javascript; charset=utf-8")
        except OSError:
            return h.send(404, "not found")
    if method == "GET" and h.headers.get("X-Quota-App") != "1":      # the GETs run schtasks and read files: a page on another site must not be able to start them (no-cors), as for a POST
        return h.send(403, "forbidden")
    body = None
    if method == "POST":
        try:
            n = int(h.headers.get("Content-Length") or 0)
            raw = h.rfile.read(n) if 0 < n <= 8192 else b""
        except (ValueError, OSError):
            raw = b""
        if h.headers.get("X-Quota-App") != "1":
            return h.send(403, "forbidden")
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
    s = _default.get("s")
    if s is None or (store is not None and s.store is not store):
        s = _default["s"] = Settings(store=store, log=log, flags=flags)
    q = dict(kv.split("=", 1) for kv in qs.split("&") if "=" in kv)
    code, obj = s.handle(method, path, q, body)
    return h.js(code, obj)
