#!/usr/bin/env python3
"""rotator-sync: keep the running rotator folder identical to this repo's windows/ folder.

  --check [--quiet] [--fetch | --no-fetch]   compare every file under windows/ at the ref with the live folder (--fetch: fetch first even when it did so recently; --no-fetch: never fetch, compare with the clone as it is)
  --pull              copy differing / missing files from the ref into the live folder (backs up first), only once GitHub's CI passed on that commit
  --selftest          run the built-in checks

Config (rotator.local.json next to this script, all keys optional):
  repoClone  path of a local clone of the repo        (or pass --repo)
  liveDir    folder the rotator runs from             (default: the folder this script is in)
Run from inside the clone itself (liveDir in the clone), there is nothing to sync: --pull is refused and --check reports no drift; `git pull` is the update there.
Python standard library only. It only ever reads the clone: it never commits, pushes or opens a PR.

CI gate: --pull installs the commit the ref names only when that commit's GitHub check runs `test` and `relaunch`, from the
github-actions app, both concluded success (asked of GitHub's public API, no token, CI_TIMEOUT s). Pending, failed, missing or
unreachable: nothing is installed and the last line says why ("waiting for CI on <sha>" / "CI failed on <sha>" / "could not check
CI for <sha>"); it never falls back to an older commit. "certificate has expired" there, on a site that is fine in a browser: `py -m pip
install certifi` (optional, see tls_context). The dashboard's Update now and its automatic updates both run --pull.
"""
import argparse
import base64
import binascii
import contextlib
import fnmatch
import io
import json
import ntpath
import os
import re
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
PREFIX = "windows/"
FETCH_EVERY = 6 * 3600
DEFAULT_STATE = os.path.join(os.path.expanduser("~"), ".claude-cli-accounts", ".rotator-drift.json")
BOM = b"\xef\xbb\xbf"


def git(repo, *args, check=True):
    p = subprocess.run(["git", "-C", repo, *args], capture_output=True)
    if check and p.returncode:
        raise SystemExit("git %s failed: %s" % (" ".join(args), p.stderr.decode("utf-8", "replace").strip()))
    return p


def norm(b):
    """Bytes compared as equal when they differ only by a UTF-8 BOM or CRLF vs LF."""
    if b.startswith(BOM):
        b = b[len(BOM):]
    return b.replace(b"\r\n", b"\n")


def is_local(rel):
    """Machine-local files (rotator.local.json, *.local.ps1) are never compared or touched; the .example. files are tracked."""
    name = os.path.basename(rel)
    return fnmatch.fnmatch(name, "*.local.*") and ".example." not in name


def repo_files(repo, ref):
    out = git(repo, "ls-tree", "-r", "--name-only", ref, PREFIX).stdout.decode("utf-8").splitlines()
    return [f[len(PREFIX):] for f in out if not is_local(f)]


def repo_bytes(repo, ref, rel):
    return git(repo, "show", "%s:%s%s" % (ref, PREFIX, rel)).stdout


def compare(repo, live, ref):
    differing, missing = [], []
    for rel in sorted(repo_files(repo, ref)):
        path = os.path.join(live, *rel.split("/"))
        if not os.path.isfile(path):
            missing.append(rel)
            continue
        with open(path, "rb") as fh:
            if norm(fh.read()) != norm(repo_bytes(repo, ref, rel)):
                differing.append(rel)
    return differing, missing


def load_json(path):
    try:
        with open(path, encoding="utf-8-sig") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def is_remote_ref(repo, ref):
    return git(repo, "show-ref", "--verify", "--quiet", "refs/remotes/" + ref, check=False).returncode == 0


def short_error(text):
    """The last two lines of a git error, short and safe to store and show: credentials in a URL (the whole user:password part, whatever characters the password holds),
    token and password values in a query string, the user's home folder (written as ~), long token-like runs and control characters removed. At most 200 characters."""
    lines = [x.strip() for x in (text or "").splitlines() if x.strip()]
    t = " ".join(lines[-2:]) or "it gave no reason"
    t = re.sub(r"[\x00-\x1f\x7f]", " ", t)
    home = os.path.expanduser("~")
    if len(home.rstrip("/\\")) > 1:
        t = re.sub("|".join(re.escape(h) for h in {home, home.replace("\\", "/"), home.replace("/", "\\")}), "~", t, flags=re.I)
    t = re.sub(r"://[^/\s]*@", "://", t)           # greedy: a password may hold an "@"; the host starts after the last one
    t = re.sub(r"(?i)([A-Za-z0-9_-]*(?:token|password|secret|api[_-]?key))=[^&\s'\"]+", r"\1=[redacted]", t)      # private_token=, client-secret=, api-key=, api_key=, access_token=, password=
    t = re.sub(r"[A-Za-z0-9_\-.+/=]{40,}", "[redacted]", t)
    return t[:200]


def maybe_fetch(repo, ref, state, force=False):
    """Fetch the clone when `ref` is a remote ref and the last fetch is older than FETCH_EVERY, or `force`, or the last fetch failed (fetchFailed: the next check tries again
    instead of waiting out the interval). A failed fetch leaves the clone as it is, forced (--fetch: the dashboard's Check now; --pull always forces) or not (the dashboard's own 6-hourly check): the state says so
    (fetchFailed, fetchError, and fetchFailedAt, which is the latest failed attempt), so the page does not call the result "up to date with GitHub". A successful fetch clears all three."""
    if not is_remote_ref(repo, ref):
        return
    st = load_json(state)
    if not force and st.get("fetchFailed") is not True and time.time() - float(st.get("fetched", 0)) < FETCH_EVERY:
        return
    p = git(repo, "fetch", "origin", check=False)
    if p.returncode:  # offline etc.: compare against what the clone already has
        err = re.sub(r"(?:[a-z]+://|git@)\S+", "[remote]", p.stderr.decode("utf-8", "replace").strip(), flags=re.I)
        err = short_error(err)
        sys.stderr.write("rotator-sync: fetch failed, using the clone as it is: %s\n" % err)
        update_state(state, lambda st: st.update({"fetchFailed": True, "fetchError": err, "fetchFailedAt": int(time.time())}))
        return

    def ok(st):
        st["fetched"] = int(time.time())
        st.pop("fetchFailed", None)
        st.pop("fetchError", None)
        st.pop("fetchFailedAt", None)
    update_state(state, ok)


def write_state(state, data):
    """Replace the state file atomically, through a temp file of its own (two writers never share one)."""
    os.makedirs(os.path.dirname(state) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(state) or ".", prefix=os.path.basename(state) + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
            fh.flush()
            os.fsync(fh.fileno())                      # a power cut after the replace must not leave an empty journal or state
        os.replace(tmp, state)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


@contextlib.contextmanager
def state_lock(state, wait=30):
    """An OS lock on <path>.lock (msvcrt.locking / fcntl.flock), released when its holder exits. Two uses: the drift state file (the dashboard's --check
    can overlap a --pull, and neither may write the state from a stale read), and a pull's journal, journal_path(live) (one pull per live folder). Waits up to `wait` s, then TimeoutError."""
    os.makedirs(os.path.dirname(state) or ".", exist_ok=True)
    fh = open(state + ".lock", "a+b")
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
                    raise TimeoutError("state lock held over %d s: %s.lock" % (wait, state))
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


def update_state(state, change):
    """One read-modify-write of the state file under state_lock(): `change(st)` edits only its own keys of the file as it is now."""
    with state_lock(state):
        st = load_json(state)
        change(st)
        write_state(state, st)


def resolve(repo, ref):
    """The commit `ref` names now. --pull resolves it once, after fetching, so a fetch running meanwhile cannot move what it compares and writes."""
    return git(repo, "rev-parse", "--verify", ref + "^{commit}").stdout.decode().strip()


CI_REPO = "EliePoltorak/agent-dashboard"      # main() refuses any other origin (trusted_origin)
CI_CHECKS = ("test", "relaunch")              # the jobs of .github/workflows/test.yml that main's branch protection requires
CI_APP = "github-actions"                     # a check run of the same name from another app does not count
CI_TIMEOUT = 10


def tls_context():
    """The default context (certificate and host name checked), plus certifi's CA list when that package is installed: Windows can hold an expired copy of a CA certificate,
    which alone makes Python refuse a valid site as "certificate has expired" (GitHub, 2026-12-28)."""
    ctx = ssl.create_default_context()
    try:
        import certifi
        ctx.load_verify_locations(certifi.where())
    except Exception:      # no certifi, a broken one, or a list that cannot be read: Windows' own list alone, as before
        pass
    return ctx


def ci_runs(sha):
    """GitHub's check runs for `sha` (the latest run per name), from the public API without a token. Raises on any network or HTTP error."""
    # shortcut: one page of 100 runs; the workflow has 2 jobs, page if it ever has ~100
    req = urllib.request.Request("https://api.github.com/repos/%s/commits/%s/check-runs?per_page=100" % (CI_REPO, sha),
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "rotator-sync"})
    with urllib.request.urlopen(req, timeout=CI_TIMEOUT, context=tls_context()) as r:
        return json.load(r)


def ci_gate(sha):
    """None when every CI_CHECKS run from CI_APP on `sha` concluded success; otherwise the reason nothing may be installed (one line)."""
    short = sha[:7]
    try:
        runs = ci_runs(sha).get("check_runs")
        if not isinstance(runs, list):
            raise ValueError("no check_runs in the answer")
    except Exception as e:      # network, HTTP (rate limit, 404), JSON: unknown is not passed
        return "could not check CI for %s (%s: %s)" % (short, type(e).__name__, str(e)[:120])
    failed, waiting = [], []
    for name in CI_CHECKS:
        mine = [r for r in runs if isinstance(r, dict) and r.get("name") == name and (r.get("app") or {}).get("slug") == CI_APP]
        if not mine:
            waiting.append("%s: not started" % name)
        for r in mine:
            if r.get("status") != "completed":
                waiting.append("%s: %s" % (name, r.get("status")))
            elif r.get("conclusion") != "success":
                failed.append("%s: %s" % (name, r.get("conclusion")))
    if failed:
        return "CI failed on %s (%s)" % (short, ", ".join(failed))
    if waiting:
        return "waiting for CI on %s (%s)" % (short, ", ".join(waiting))
    return None


def server_blobs(repo, ref):
    """The git blob id of each dashboard server file (SERVER_FILES) at `ref`, {name: id}, null for one the commit does not have (git answered, and the path is not in the commit); None when git itself failed for any of them
    (not known: the caller leaves serverBlobs out, and the dashboard falls back to comparing commits). The dashboard keys its hold on a commit whose new server code would not start
    on these: a later commit that leaves the server files as they are is still the same code."""
    out = {}
    for name in SERVER_FILES:
        p = git(repo, "ls-tree", ref, "--", PREFIX + name, check=False)
        if p.returncode:
            return None
        parts = p.stdout.decode().split()      # "<mode> blob <id>\t<path>", or nothing when the commit has no such path
        out[name] = parts[2] if len(parts) >= 3 and parts[1] == "blob" else None
    return out


def record(repo, live, ref, state, at=None):
    """Compare live with `at` (a resolved commit; default: `ref` resolved here, once, for the compare, the short sha and the blobs alike) and write the drift state, labelled with `ref`;
    `serverBlobs`: server_blobs of that commit, left out (and any older one removed) when git failed to give them."""
    at = at or resolve(repo, ref)
    differing, missing = compare(repo, live, at)
    sha = git(repo, "rev-parse", "--short", at).stdout.decode().strip()
    blobs = server_blobs(repo, at)

    def change(st):
        st.update({"checked": int(time.time()), "ref": "%s %s" % (ref, sha), "differing": sorted(differing + missing), "missingLive": missing})
        if blobs is None:
            st.pop("serverBlobs", None)
        else:
            st["serverBlobs"] = blobs
    update_state(state, change)
    return differing, missing, sha


def roll_back(plan):
    """Put back every file of a pull's plan [(dest, backup or None)] that was swapped (its .tmp-sync is gone): a replaced one from its backup,
    which only exists once complete (written as .part, then renamed), an added one removed. A file not swapped is left as it is, so a backup
    that died half-written never lands on an intact live file. A replaced file is restored atomically: the backup is copied to a sibling `.restore-sync` and
    renamed over the live file, so a rollback killed mid-copy (restoring rotator-sync.py itself, say) leaves the live file whole (the old one or the restored
    one, never a truncated one) and the next run can still recover. Two passes, because the .tmp-sync files are the only record of which swaps happened and a
    rollback killed part-way must leave that record whole: pass 1 reads it for EVERY file before it changes any, then restores (copying a backup again, or
    removing an already-removed added file, is harmless, so a second run finishes what a killed one began); pass 2, once all of them are restored, removes the
    .tmp-sync, .restore-sync and .part leftovers. -> (how many were put back, the paths that could not be)."""
    done, bad = 0, []
    swapped = [not os.path.exists(dest + ".tmp-sync") for dest, _ in plan]   # all decided before the first restore
    for (dest, bak), was_swapped in reversed(list(zip(plan, swapped))):
        try:
            if was_swapped and bak and os.path.exists(bak):
                shutil.copy2(bak, dest + ".restore-sync")
                os.replace(dest + ".restore-sync", dest)
                done += 1
            elif was_swapped and not bak and os.path.exists(dest):
                os.remove(dest)
                done += 1
        except OSError:
            bad.append(dest)
    for dest, bak in plan:
        for junk in (bak and bak + ".part", dest + ".restore-sync", dest + ".tmp-sync"):   # .tmp-sync last: it is the record; an added file has no backup (bak None)
            if junk:
                with contextlib.suppress(OSError):
                    os.remove(junk)
    return done, bad


def journal_files(j):
    """The journal's plan (its "files" list), or None when the journal could not be read or is not one (a lock, a crash mid-write before fsync)."""
    f = j.get("files") if isinstance(j, dict) else None
    return f if isinstance(f, list) else None


def update_finished(j):
    """True when no planned file of the journal's pull still has its .tmp-sync. A .tmp-sync goes away when its file is swapped in, and a rollback removes the
    leftovers only after it has restored every file, so none left means either every swap happened (the journal outlived the pull: its delete failed) or a
    rollback already put everything back. A pull killed before its first swap, or part-way through them, still has .tmp-sync files: not finished, rolled back.
    A journal with no readable plan is never "finished" (roll_back_journal leaves it in place)."""
    plan = journal_files(j)
    if plan is None:
        return False
    return not any(isinstance(e, list) and e and isinstance(e[0], str) and os.path.exists(e[0] + ".tmp-sync") for e in plan)


def roll_back_journal(jpath):
    """Roll back the journal at `jpath` and delete it (a delete that fails leaves it, with a warning). The caller holds the journal's lock. -> (put back, could not), or None when there is none, when every swap
    happened (no planned .tmp-sync is left: it is only deleted, nothing is restored), or when it cannot be read (left in place, with a warning: --pull stops on it).
    The tuple carries a third item: {path: its backup (None for a file the update added, which has none)} for the files that could not be put back, so the line that asks for a restore by hand can name each one's copy."""
    if not os.path.exists(jpath):
        return None                                     # the pull finished meanwhile and took its journal away
    j = load_json(jpath)
    if journal_files(j) is None:         # unreadable: no plan to judge the swaps by, so neither "finished" nor a rollback; --pull stops on it
        sys.stderr.write("rotator-sync: the update journal %s cannot be read just now (it may be held for a moment: try again); left in place."
                         " If it stays unreadable, check the live files, delete it by hand, then run --pull\n" % jpath)
        return None
    if update_finished(j):
        if drop_journal(jpath):      # a delete that failed has already said so, and "it was removed" would contradict it
            sys.stderr.write("rotator-sync: an interrupted update's journal showed no swap left to undo; it was removed\n")      # say so: the dashboard reads a silent recovery as "there was no journal"
        return None
    plan = [tuple(e) for e in j.get("files") or []]
    done, bad = roll_back(plan)
    drop_journal(jpath)                                 # one that cannot be deleted stays, with a warning; --pull checks for it
    return done, bad, {dest: bak for dest, bak in plan if dest in bad}


def drop_journal(jpath, tries=3, pause=0.2):
    """Delete a pull's journal, trying `tries` times (a Windows handle without share-delete is usually gone a moment later); one that still cannot be deleted is
    warned about, never an error (an update that is already in place must still report success). -> True when the journal is gone, False when it could not be deleted."""
    for n in range(tries):
        try:
            os.remove(jpath)
            return True
        except FileNotFoundError:
            return True
        except OSError as e:
            err = e
            if n + 1 < tries:
                time.sleep(pause)
    sys.stderr.write("rotator-sync: warning: could not delete the update journal %s (%s: %s); delete it by hand, or the next --check deletes it, since no swap is left to undo\n"
                     % (jpath, type(err).__name__, err))
    return False


def restore_note(dest, backups):
    """One file that a recovery could not put back, for the line that asks for a restore by hand: with the backup to restore it from, or (an added file has none) the plain advice to delete it. `backups`: roll_back_journal's third item (None: not known)."""
    if not backups or dest not in backups:
        return dest
    bak = backups[dest]
    return "%s (from %s)" % (dest, os.path.basename(bak)) if bak else "%s (added by the update: delete it)" % dest


def say_recovered(res):
    if res:
        done, bad, backups = res
        sys.stderr.write("rotator-sync: recovered an interrupted update: %d file(s) put back%s\n"
                         % (done, "; restore by hand: " + ", ".join(restore_note(d, backups) for d in bad) if bad else ""))


def journal_path(live):
    """A pull's journal, and (with ".lock" appended) its lock, live in the LIVE folder: that folder is what the transaction protects, and the staged
    .tmp-sync names are fixed per file in it, so every pull and --check on one folder must meet at one lock whatever --state each was given.
    `compare` only looks at files the repo has, so these never show as drift."""
    return os.path.join(live, ".rotator-sync.pull-journal.json")


def recover(live):
    """A --pull that died mid-swap left its journal (journal_path(live), in the live folder): put every file back and say so. Skipped while a pull holds
    the journal's lock, so a --check never undoes a pull that is still running. (--pull itself holds that lock for its whole run and calls
    roll_back_journal directly: the lock is not re-entrant, a second handle on it would always be refused.)"""
    jpath = journal_path(live)
    if not os.path.exists(jpath):
        return
    try:
        with state_lock(jpath, wait=0):
            res = roll_back_journal(jpath)
    except TimeoutError:
        sys.stderr.write("rotator-sync: an update's journal is held by a running update; not recovered\n")      # not silence: "no line" means there was no journal
        return
    say_recovered(res)


def cmd_check(repo, live, ref, state, quiet, fetch=False, no_fetch=False):
    recover(live)
    if not no_fetch:       # --no-fetch: the dashboard's recovery check after a timed-out pull, which must not wait on the network that probably made it time out
        maybe_fetch(repo, ref, state, force=fetch)       # --fetch: the dashboard's "Check now" must look at GitHub, not at a fetch from under FETCH_EVERY ago
    differing, missing, sha = record(repo, live, ref, state)
    if not quiet:
        if not (differing or missing):
            print("rotator-sync: %s is identical to %s %s" % (live, ref, sha))
        else:
            print("rotator-sync: %s differs from %s %s" % (live, ref, sha))
            for f in differing:
                print("  differing:    " + f)
            for f in missing:
                print("  missing-live: " + f)
    return 1 if (differing or missing) else 0


def cmd_pull(repo, live, ref, state):
    # ONE lock spans the whole pull -- recovery, fetch, staging, swap, cleanup -- and is taken without waiting. The staged copies have fixed
    # <dest>.tmp-sync names, so a second pull that staged before it learned of the first would overwrite, then delete, the first one's files
    # mid-install. A second pull therefore stops here, before it has written anything. The lock is the live folder's (journal_path), not the --state's:
    # two pulls on one folder with different --state files must still meet at it.
    jpath = journal_path(live)
    lock = state_lock(jpath, wait=0)
    try:
        lock.__enter__()
    except TimeoutError:
        sys.stderr.write("rotator-sync: another update is running; nothing was changed\n")
        return 1
    try:
        return pull_locked(repo, live, ref, state, jpath)
    finally:
        lock.__exit__(None, None, None)


SERVER_FILES = ("usage-history.py", "dashboard_settings.py")      # the dashboard's server code (the second is imported once at start): a running server keeps the old version until it is restarted
PAGE_FILES = ("usage-dashboard.template.html", "usage-sim.js", "settings.js")      # re-read on every request: new as soon as they are replaced
DASHBOARD_TASK = "Claude usage dashboard"           # the logon task usage-app-install.ps1 registers
LEGACY_DASHBOARD_TASK = "Claude usage history"      # installer uses this only when the current task doesn't exist
TASK_NS = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"


def task_xml(name, diagnostics=None):
    """(xml, missing) from the read-only Scheduler API. Only ERROR_FILE_NOT_FOUND from GetTask proves absence."""
    if os.name != "nt":
        return None, False

    def unknown(reason):
        if diagnostics is not None:
            diagnostics.append(reason)
        return None, False

    # schtasks reports missing and access denied with the same exit code and localized messages.
    # The in-box PowerShell exposes Scheduler's HRESULT. Send one text reply rather than
    # propagating custom exit codes through PowerShell's process-level error handling.
    powershell = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    script = r"""
$ErrorActionPreference = 'Stop'
$stage = 'create service'
try {
    $service = New-Object -ComObject Schedule.Service
    $stage = 'connect'
    [void]$service.Connect()
    $stage = 'open root'
    $root = $service.GetFolder('\')
    $stage = 'lookup'
    $task = $root.GetTask(%s)
    $stage = 'read XML'
    $xmlBytes = [Text.Encoding]::UTF8.GetBytes([string]$task.Xml)
    Write-Output ('XML ' + [Convert]::ToBase64String($xmlBytes))
} catch {
    $codes = @()
    for ($cause = $_.Exception; $null -ne $cause; $cause = $cause.InnerException) {
        $codes += $cause.HResult
    }
    if ($stage -eq 'lookup' -and $codes -contains -2147024894) {
        Write-Output 'MISSING'
    } else {
        Write-Output ('ERROR ' + $stage + ' HRESULT ' + ($codes -join ','))
    }
}
""" % ps_quote(name)
    # EncodedCommand takes UTF-16LE, avoiding Windows command-line quoting of script
    # newlines and embedded literals. The reply is ASCII regardless of console code page.
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    try:
        r = subprocess.run([powershell, "-NoLogo", "-NoProfile", "-NonInteractive", "-OutputFormat", "Text", "-EncodedCommand", encoded],
                           capture_output=True, timeout=20, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        return unknown(type(e).__name__)
    if r.returncode:
        detail = short_error(r.stderr.decode("utf-8", "replace")) if diagnostics is not None else ""
        return unknown("PowerShell exit %d: %s" % (r.returncode, detail))
    reply = r.stdout.strip()
    if reply == b"MISSING":
        return None, True
    if reply.startswith(b"XML "):
        try:
            return base64.b64decode(reply[4:], validate=True).decode("utf-8"), False
        except (binascii.Error, UnicodeDecodeError):
            return unknown("invalid Scheduler XML encoding")
    if re.fullmatch(rb"ERROR (?:create service|connect|open root|lookup|read XML) HRESULT (?:-?\d+(?:,-?\d+)*)?", reply):
        return unknown(reply.decode("ascii"))
    return unknown("unexpected Scheduler reply (%d bytes)" % len(reply))


def dashboard_script_dir(xml):
    """Trust the dashboard action's absolute script path, not its unrelated current working directory."""
    if not xml:
        return None
    try:
        task = ET.fromstring(xml)
    except (ET.ParseError, ValueError):
        return None
    actions = task.find(TASK_NS + "Actions")
    if task.tag != TASK_NS + "Task" or actions is None or len(actions) != 1 or actions[0].tag != TASK_NS + "Exec":
        return None
    cmd = actions[0].findtext(TASK_NS + "Command", "").strip().strip('"')
    if ntpath.basename(cmd).lower() not in ("python.exe", "pythonw.exe"):
        return None
    args = actions[0].findtext(TASK_NS + "Arguments", "")
    m = re.match(r'^\s*(?:"([^"]+)"|([^\s"]+))\s+--serve(?:\s|$)', args)
    script = (m.group(1) or m.group(2)) if m else ""
    if (ntpath.basename(script).lower() != "usage-history.py" or not ntpath.isabs(script)
            or not ntpath.splitdrive(script)[0] or re.search(r"%[^%]+%", script)):
        return None             # relative/ambiguous/expandable paths are not proof of which copy runs
    return ntpath.dirname(script)


def task_dir():
    """(task name, folder): the current dashboard task wins even if it cannot be read or recognized."""
    xml, missing = task_xml(DASHBOARD_TASK)
    if missing:
        xml, missing = task_xml(LEGACY_DASHBOARD_TASK)
        if not missing:
            return LEGACY_DASHBOARD_TASK, dashboard_script_dir(xml)
    return DASHBOARD_TASK, dashboard_script_dir(xml)


def task_here(live):
    """(here, folder, task name): True here, False in another existing folder, None if not verified."""
    name, d = task_dir()
    # Do not expand variables: $NAME is literal in Windows task actions, and
    # Task Scheduler's cached %NAME% values may not match this process's.
    if d is None or "?" in d or "\ufffd" in d or not os.path.isdir(d):
        return None, d, name
    return os.path.normcase(os.path.realpath(d)) == os.path.normcase(os.path.realpath(live)), d, name


def ps_quote(s):
    """A PowerShell single-quoted literal: no $ or backtick expansion. PowerShell also closes such a string on the typographic quotes U+2018-U+201B, so every one of them is doubled too."""
    return "'" + "".join(c * 2 if c in "'\u2018\u2019\u201a\u201b" else c for c in s) + "'"


INSTALL_FILE = "usage-app-install.ps1"              # the task's settings (priority, port, state folder) are saved only when it is registered: a new installer needs a re-run
PROXY_FILES = ("claude-rotate-proxy.py", "rotator_access.py")   # the long-running proxy loads both at start
PROXY_TASK = "Claude rotate proxy"


def pull_locked(repo, live, ref, state, jpath):
    say_recovered(roll_back_journal(jpath))
    if os.path.exists(jpath) and journal_files(load_json(jpath)) is None:
        sys.stderr.write("rotator-sync: the earlier update's journal %s cannot be read, so nothing was changed (see above)\n" % jpath)
        return 1
    if os.path.exists(jpath):                           # recovery could not delete it: staging would write a new journal over it
        sys.stderr.write("rotator-sync: the earlier update's journal %s could not be deleted; delete it by hand once nothing holds it, then run --pull again; nothing was changed\n" % jpath)
        return 1
    maybe_fetch(repo, ref, state, force=True)
    at = resolve(repo, ref)
    differing, missing = compare(repo, live, at)
    why = (differing or missing) and ci_gate(at)       # only a commit whose CI passed is installed; nothing to install needs no CI
    if why:
        record(repo, live, ref, state, at)             # the page then shows the commit and files that are waiting, not the last check's
        sys.stderr.write("rotator-sync: %s; nothing was installed\n" % why)
        return 1
    stamp = time.strftime("%Y%m%d-%H%M%S")
    # All or nothing: a half-applied update (a script replaced before the new file it imports arrives) cannot start. So every new
    # version is read and written to a .tmp-sync sibling first, touching nothing live; only then is each one swapped in, after a
    # backup, and any failure puts back every file already swapped (and removes the ones added) before it is reported. Added files go in first,
    # so a new file a changed one imports is there before it; the plan is journaled before the first swap, so a killed pull is rolled back
    # by the next --pull or --check.
    for dirpath, _, names in os.walk(live):             # a killed run's leftover staged copies; this pull holds the journal's lock, so none belongs to a running one
        for n in names:
            if n.endswith(".tmp-sync"):
                with contextlib.suppress(OSError):
                    os.remove(os.path.join(dirpath, n))
    staged = []
    try:
        for rel in missing + differing:
            dest = os.path.join(live, *rel.split("/"))
            data = repo_bytes(repo, at, rel)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest + ".tmp-sync", "wb") as fh:
                fh.write(data)
            staged.append((rel, dest))
    except BaseException:
        for rel in missing + differing:                 # the ones staged, and the one that failed half-written
            with contextlib.suppress(OSError):
                os.remove(os.path.join(live, *rel.split("/")) + ".tmp-sync")
        raise
    plan = [(dest, "%s.bak-sync-%s" % (dest, stamp) if rel in differing else None) for rel, dest in staged]
    if plan:
        write_state(jpath, {"files": plan})
    try:
        for dest, bak in plan:
            if bak:
                shutil.copy2(dest, bak + ".part")
                os.replace(bak + ".part", bak)          # a backup exists only once it is complete
            os.replace(dest + ".tmp-sync", dest)
        err = None
    except OSError as e:
        err, (_, bad) = e, roll_back(plan)
    drop_journal(jpath)                                 # a delete that fails is a warning: with no .tmp-sync left, recovery only deletes the journal
    if err:
        e = err
        sys.stderr.write("rotator-sync: the update failed (%s: %s); %s\n" % (type(e).__name__, e, "every file was put back as it was" if not bad else
                         "these could not be put back, restore by hand: %s" % ", ".join(restore_note(d, {dest: bak for dest, bak in plan}) for d in bad)))
        record(repo, live, ref, state, at)
        return 1
    try:
        record(repo, live, ref, state, at)              # before any output (#58): a print that fails must not leave a finished pull unrecorded
        rec_err = None
    except (Exception, SystemExit) as e:                 # git() reports a failed read with SystemExit
        rec_err = e                                     # the files are swapped: still say so (and what to restart) before failing
    for rel, _ in staged:
        print("%s %s" % ("added   " if rel in missing else "replaced", rel))
    if differing:      # for a person reading the output or the log: which stamp the backups carry (the dashboard finds the backup to name by comparing bytes with the running code, not from this line)
        print("rotator-sync: replaced files were backed up as <name>.bak-sync-%s" % stamp)
    if not (differing or missing):
        print("rotator-sync: nothing to pull, live already matches the ref")
    installer = any(rel == INSTALL_FILE and rel not in missing for rel, _ in staged)      # replaced, not added: an installer new to this folder cannot have registered a task from it
    server = any(rel in SERVER_FILES for rel, _ in staged)
    # #58: the installer re-registers the task to the folder it is run from, so it is named only when the task runs from this one.
    page = any(rel in PAGE_FILES for rel, _ in staged)
    # Only one dashboard notice. Re-running the installer already restarts the server,
    # and a page-only hint must not contradict the advice for a task registered elsewhere.
    if installer or server:
        here, where, name = task_here(live)
        notice = "the dashboard installer changed" if installer else "the usage dashboard's files changed"
        # Report task-action paths as one line of diagnostic text, never as a command.
        shown = None if where is None else "".join(c if c.isprintable() else ascii(c)[1:-1] for c in where)
        combined = ("; re-running the installer from the verified, updated folder restarts the dashboard on the new server files; "
                    "then reload any open dashboard windows") if installer and server else ""
        if here is False:
            print('rotator-sync: %s in this folder; the logon task "%s" runs from %s, not this folder, so leave this folder\'s installer alone '
                  '(running it would move the task here); update that folder instead%s' % (notice, name, shown, combined))
        elif here is None:
            reported = ' The reported folder "%s" is unverified.' % shown if shown is not None else ""
            followup = combined or ("; reload any open dashboard windows after restarting" if server or page else "")
            print('rotator-sync: %s; the registered folder could not be verified.%s Before re-running the installer, check the usage-history.py path in the '
                  'logon task "%s" in Task Scheduler and use that folder%s' % (notice, reported, name, followup))
        elif installer:
            print('rotator-sync: %s; the logon task "%s" keeps the settings it was registered with until you re-run, from a PowerShell prompt, '
                  'pwsh -File %s (a re-run keeps the task\'s port and state folder; give -Port, or set QUOTA_STATE_DIR, only to change them)%s'
                  % (notice, name, ps_quote(os.path.join(live, INSTALL_FILE)),
                     "; the usage dashboard's server files changed too, and the re-run also restarts the dashboard on them; then reload any open dashboard windows" if server else
                     "; then reload any open dashboard windows" if page else ""))
        else:
            print("rotator-sync: %s; the page is already the new one, but the running server is still the old code: restart it now so the two match: "
                  're-run, from a PowerShell prompt, pwsh -File %s (it keeps the task\'s port and state folder, stops the running dashboard, wherever it was started from, '
                  'and starts it again; the logon task is "%s"), and reload any open dashboard windows' % (notice, ps_quote(os.path.join(live, INSTALL_FILE)), name))
    elif page:
        print("rotator-sync: the usage dashboard's page is updated (reload any open dashboard windows); if usage-history.py or dashboard_settings.py changed in an earlier pull and the dashboard "
              "was not restarted since, restart it from its registered folder")
    if any(rel in PROXY_FILES for rel, _ in staged):
        # the rotate proxy imported rotator_access.py at start; its task relaunches it within a minute once it is stopped
        print("rotator-sync: the rotate proxy's files changed; stop the running proxy (Task Scheduler task \"%s\") and it is "
              "relaunched with the new code within a minute" % PROXY_TASK)
    if rec_err is not None:
        raise rec_err
    return 0


# ---------------------------------------------------------------------------------------------
def selftest():
    def rmtree(p):
        def onerr(fn, path, _):
            os.chmod(path, stat.S_IWRITE)
            fn(path)
        shutil.rmtree(p, onerror=onerr)

    def write(path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)

    root = tempfile.mkdtemp(prefix="rotator-sync-selftest-")
    real_task_dir = task_dir
    globals()["task_dir"] = lambda: (DASHBOARD_TASK, None)      # fixtures never read this machine's dashboard tasks
    real_ci_runs = ci_runs
    for broken in (None, type("certifi", (), {}), type("certifi", (), {"where": staticmethod(lambda: os.path.join(tempfile.gettempdir(), "no-such-list.pem"))})):      # None: `import certifi` raises ImportError
        had = sys.modules.get("certifi", False)
        sys.modules["certifi"] = broken
        try:
            ctx = tls_context()
        finally:
            sys.modules.pop("certifi") if had is False else sys.modules.__setitem__("certifi", had)
        assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname, "without a usable certifi the check stays on"
    added, real_default, had = [], ssl.create_default_context, sys.modules.get("certifi", False)
    fake_ctx = type("Ctx", (), {"load_verify_locations": lambda self, cafile: added.append(cafile)})()
    ssl.create_default_context = lambda: fake_ctx
    sys.modules["certifi"] = type("certifi", (), {"where": staticmethod(lambda: "certifi.pem")})
    try:
        assert tls_context() is fake_ctx and added == ["certifi.pem"], "certifi's list is added to the default context"
    finally:
        ssl.create_default_context = real_default
        sys.modules.pop("certifi") if had is False else sys.modules.__setitem__("certifi", had)
    ci_ok = {"check_runs": [{"name": n, "status": "completed", "conclusion": "success", "app": {"slug": CI_APP}} for n in CI_CHECKS]}
    globals()["ci_runs"] = lambda sha: ci_ok      # offline: every pull below sees CI passed, except where the CI gate itself is tested
    try:
        repo, live, state = (os.path.join(root, n) for n in ("repo", "live", "state.json"))
        os.makedirs(repo)
        git(repo, "init", "-q")
        git(repo, "config", "user.name", "Self Test")
        git(repo, "config", "user.email", "selftest@example.com")
        git(repo, "config", "commit.gpgsign", "false")
        git(repo, "config", "core.autocrlf", "false")  # the real repo is `* -text`; keep the self-test bytes as written

        def check(label, cond):
            print("  %s  %s" % ("ok  " if cond else "FAIL", label))
            if not cond:
                raise SystemExit(1)

        files = {"a.ps1": b"one\r\ntwo\r\n", "b.py": b"print(1)\n", "c.ps1": b"x\r\n", "fixtures/f.json": b"{}\n", "missing.txt": b"m\n"}
        for rel, data in files.items():
            write(os.path.join(repo, "windows", rel), data)
        write(os.path.join(repo, "stray.txt"), b"not a fixture\n")      # an untracked file the fixture commit must not take
        git(repo, "add", "--", *["windows/" + rel for rel in files])
        check("the fixture files, and only they, are staged", git(repo, "diff", "--cached", "--name-only").stdout.decode().split()
              == sorted("windows/" + rel for rel in files))
        git(repo, "commit", "-q", "-m", "init")
        for rel, data in files.items():
            if rel != "missing.txt":
                write(os.path.join(live, rel), data)

        d, m = compare(repo, live, "HEAD")
        check("identical files are not reported; absent one is missing-live", d == [] and m == ["missing.txt"])
        write(os.path.join(live, "missing.txt"), b"m\n")
        check("fully identical -> exit 0", cmd_check(repo, live, "HEAD", state, True) == 0)
        write(os.path.join(live, "a.ps1"), BOM + b"one\ntwo\n")
        check("CRLF/LF and BOM only is the same", compare(repo, live, "HEAD") == ([], []))
        write(os.path.join(live, "b.py"), b"print(2)\n")
        write(os.path.join(live, "live-only.ps1"), b"x\n")
        write(os.path.join(live, "rotator.local.json"), b"{}\n")
        check("content difference -> exit 1", cmd_check(repo, live, "HEAD", state, True) == 1)
        d, m = compare(repo, live, "HEAD")
        check("only b.py differs; live-only and *.local.* ignored", d == ["b.py"] and m == [])
        st = load_json(state)
        check("state file written", st["differing"] == ["b.py"] and st["ref"].startswith("HEAD ") and st["checked"] > 0)
        os.remove(os.path.join(live, "fixtures", "f.json"))
        check("missing-live inside a subfolder", compare(repo, live, "HEAD") == (["b.py"], ["fixtures/f.json"]))

        write(os.path.join(live, "a.ps1"), b"one\nTWO\n")
        # --pull gets the repo bytes before it touches a live file: a git failure leaves the live script whole
        real_rb, seen = repo_bytes, []

        def failing_rb(repo_, ref_, rel_):
            seen.append(rel_)
            if rel_ == "b.py" and seen.count("b.py") > 1:      # compare() reads it once; the pull's own read fails
                raise SystemExit("git show failed")
            return real_rb(repo_, ref_, rel_)
        globals()["repo_bytes"] = failing_rb
        try:
            try:
                cmd_pull(repo, live, "HEAD", state)
            except SystemExit:
                pass
        finally:
            globals()["repo_bytes"] = real_rb
        with open(os.path.join(live, "b.py"), "rb") as fh:
            check("a failed pull leaves the live file intact", fh.read() == b"print(2)\n")
        check("a failed pull leaves no temp file", not any(n.endswith(".tmp-sync") for n in os.listdir(live)))

        # --pull is all or nothing: a swap failing part-way puts back every file already swapped and removes the ones it added
        before_ = {n: open(os.path.join(live, n), "rb").read() for n in ("a.ps1", "b.py", "c.ps1")}
        os.remove(os.path.join(live, "missing.txt"))
        real_replace, swaps = os.replace, []

        def failing_replace(src, dst):
            if str(src).endswith(".tmp-sync"):
                swaps.append(dst)
                if len(swaps) == 3:
                    raise PermissionError("in use")
            return real_replace(src, dst)
        os.replace = failing_replace
        try:
            rc_ = cmd_pull(repo, live, "HEAD", state)
        except OSError:
            rc_ = "raised"
        finally:
            os.replace = real_replace
        check("a failed swap reports failure", rc_ == 1 and len(swaps) == 3)
        check("... and live is exactly as before", {n: open(os.path.join(live, n), "rb").read() for n in before_} == before_
              and not os.path.exists(os.path.join(live, "missing.txt")) and not any(n.endswith(".tmp-sync") for n in os.listdir(live)))
        for n in os.listdir(live):
            if ".bak-sync-" in n:
                os.remove(os.path.join(live, n))

        check("added files go in before changed ones", [os.path.basename(x) for x in swaps[:2]] == ["f.json", "missing.txt"])
        # a pull killed mid-swap leaves its journal: the next --check rolls everything back and says so
        swaps.clear()

        def killing_replace(src, dst):
            if str(src).endswith(".tmp-sync"):
                swaps.append(dst)
                if len(swaps) == 3:
                    raise KeyboardInterrupt
            return real_replace(src, dst)
        os.replace = killing_replace
        try:
            cmd_pull(repo, live, "HEAD", state)
        except KeyboardInterrupt:
            pass
        finally:
            os.replace = real_replace
        check("a killed pull leaves its journal and a half-applied live", os.path.exists(journal_path(live)) and os.path.exists(os.path.join(live, "missing.txt")))
        # a backup that died half-written never lands on an intact live file: only a swapped entry (no .tmp-sync left) is put back
        rb = os.path.join(root, "rb")
        os.makedirs(rb)
        for name, part, final in (("p.py", True, False), ("q.py", False, True)):
            write(os.path.join(rb, name), b"A" * 1000)
            write(os.path.join(rb, name + ".tmp-sync"), b"new")                # not swapped yet
            if part:
                write(os.path.join(rb, name + ".bak-sync-X.part"), b"A" * 300)  # the backup copy died at 300 bytes
            if final:
                write(os.path.join(rb, name + ".bak-sync-X"), b"A" * 300)       # a truncated backup under its final name (the old copy)
        got_ = roll_back([(os.path.join(rb, n), os.path.join(rb, n + ".bak-sync-X")) for n in ("p.py", "q.py")])
        check("an unswapped entry is left intact, its temps removed, and not counted",
              got_ == (0, []) and all(os.path.getsize(os.path.join(rb, n)) == 1000 for n in ("p.py", "q.py")) and sorted(os.listdir(rb)) == ["p.py", "q.py", "q.py.bak-sync-X"])
        # a rollback killed mid-copy never leaves the live file truncated: the restore copies to a sibling and renames it over, so the next run can still recover
        rr = os.path.join(root, "rr")
        rdest, rbak = os.path.join(rr, "r.py"), os.path.join(rr, "r.py.bak-sync-X")
        write(rdest, b"NEW" * 100)                     # swapped in (no .tmp-sync): to be restored from its backup
        write(rbak, b"OLD" * 100)
        real_copy2, killed_ = shutil.copy2, []

        def dying_copy2(src, dst, *a, **k):
            if not killed_ and os.path.abspath(dst).startswith(os.path.abspath(rdest)):   # the first write toward the live file (or its sibling) dies half-way
                killed_.append(dst)
                with open(dst, "wb") as fh:
                    fh.write(b"OL")
                raise KeyboardInterrupt
            return real_copy2(src, dst, *a, **k)
        shutil.copy2 = dying_copy2
        try:
            roll_back([(rdest, rbak)])
        except KeyboardInterrupt:
            pass
        finally:
            shutil.copy2 = real_copy2
        check("a rollback killed mid-copy leaves the live file whole, not truncated", killed_ and open(rdest, "rb").read() == b"NEW" * 100)
        got_ = roll_back([(rdest, rbak)])
        check("a second rollback restores it and leaves no .restore-sync or .part behind",
              got_ == (1, []) and open(rdest, "rb").read() == b"OLD" * 100 and sorted(os.listdir(rr)) == ["r.py", "r.py.bak-sync-X"])
        write(rdest + ".restore-sync", b"stale")       # a leftover from a kill is removed by the next rollback
        roll_back([(rdest, rbak)])
        check("a .restore-sync leftover is removed by the next rollback", not os.path.exists(rdest + ".restore-sync"))
        import threading
        held_, go_ = threading.Event(), threading.Event()

        def holder_():
            with state_lock(journal_path(live)):
                held_.set()
                go_.wait(5)
        th_ = threading.Thread(target=holder_)
        th_.start()
        held_.wait(5)
        held_err_ = io.StringIO()
        with contextlib.redirect_stderr(held_err_):
            recover(live)
        go_.set()
        th_.join()
        check("a running pull's journal is left alone", os.path.exists(journal_path(live)))
        check("... and recovery says it is held by a running update and not recovered", "held by a running update; not recovered" in held_err_.getvalue())
        cmd_check(repo, live, "HEAD", state, True)
        check("the next --check rolls the interrupted update back", not os.path.exists(journal_path(live))
              and {n: open(os.path.join(live, n), "rb").read() for n in before_} == before_ and not os.path.exists(os.path.join(live, "missing.txt"))
              and not any(n.endswith(".tmp-sync") for n in os.listdir(live)))
        # a journal that vanishes as recovery takes the lock (its pull just finished) is no error; a pull that cannot get the journal's lock
        # (another pull) stops with nothing changed and its staged copies removed
        real_lock, jp_ = state_lock, journal_path(live)
        write_state(jp_, {"files": []})

        @contextlib.contextmanager
        def vanishing(path, wait=30):
            with real_lock(path, wait):
                with contextlib.suppress(OSError):
                    os.remove(jp_)
                yield
        globals()["state_lock"] = vanishing
        try:
            recover(live)
            ok_ = True
        except Exception:
            ok_ = False
        finally:
            globals()["state_lock"] = real_lock
        check("a journal that vanishes under the lock is no error", ok_)
        write(os.path.join(live, "b.py"), b"print(5)\n")
        held_, go_ = threading.Event(), threading.Event()
        th_ = threading.Thread(target=holder_)
        th_.start()
        held_.wait(5)
        write(os.path.join(live, "b.py.tmp-sync"), b"the first pull's staged copy")     # what the running pull has staged, under the fixed name
        globals()["state_lock"] = lambda path, wait=30: real_lock(path, 0.3 if path == jp_ else wait)
        try:
            rc_ = cmd_pull(repo, live, "HEAD", state)
        finally:
            globals()["state_lock"] = real_lock
            go_.set()
            th_.join()
        # the lock is taken before anything is staged: the blocked pull must not overwrite or delete the first pull's staged file
        check("a pull blocked by another pull does not touch the running pull's staged copies",
              rc_ == 1 and open(os.path.join(live, "b.py.tmp-sync"), "rb").read() == b"the first pull's staged copy")
        os.remove(os.path.join(live, "b.py.tmp-sync"))
        check("a pull blocked by another pull changes nothing and leaves no temp", rc_ == 1 and open(os.path.join(live, "b.py"), "rb").read() == b"print(5)\n"
              and not any(n.endswith(".tmp-sync") for n in os.listdir(live)))
        # the lock belongs to the LIVE folder, not to --state: a pull given a DIFFERENT --state for the same live folder meets the same lock, stops, and writes nothing
        # (the staged .tmp-sync names are fixed per file in live, so two pulls that did not meet would delete each other's files mid-install)
        state_b = os.path.join(root, "other-state-dir", "state.json")
        held_, go_ = threading.Event(), threading.Event()
        th_ = threading.Thread(target=holder_)
        th_.start()
        held_.wait(5)
        write(os.path.join(live, "b.py.tmp-sync"), b"the first pull's staged copy")
        err_b = io.StringIO()
        try:
            with contextlib.redirect_stderr(err_b):
                rc_b = cmd_pull(repo, live, "HEAD", state_b)
        finally:
            go_.set()
            th_.join()
        check("a pull on the same live folder under a different --state stops on the running pull's lock and writes nothing",
              rc_b == 1 and "another update is running" in err_b.getvalue() and not os.path.exists(state_b)
              and open(os.path.join(live, "b.py.tmp-sync"), "rb").read() == b"the first pull's staged copy" and open(os.path.join(live, "b.py"), "rb").read() == b"print(5)\n")
        os.remove(os.path.join(live, "b.py.tmp-sync"))
        # an unreadable journal is neither treated as finished nor rolled back: it is left, and a --pull stops on it
        with open(jp_, "wb") as fh_:
            fh_.write(b"")
        check("an unreadable journal is left in place, not deleted as finished", roll_back_journal(jp_) is None and os.path.exists(jp_))
        check("... and a --pull stops on it", cmd_pull(repo, live, "HEAD", state) == 1 and os.path.exists(jp_))
        os.remove(jp_)
        # a file that could not be put back is named with the backup to restore it from; one the update added has none and is to be deleted
        stamp_bak_ = os.path.join(live, "keep.py.bak-sync-20260102-030405")
        write(stamp_bak_, b"OLD")
        write(os.path.join(live, "later.py.tmp-sync"), b"x")      # a swap still to come: the journal is not "finished"
        write_state(jp_, {"files": [[os.path.join(live, "no-such-folder", "keep.py"), stamp_bak_], [os.path.join(live, "later.py"), None]]})      # keep.py's folder is missing: the restore cannot copy there
        res_j = roll_back_journal(jp_)
        err_j = io.StringIO()
        with contextlib.redirect_stderr(err_j):
            say_recovered(res_j)
        check("a recovery that could not put a file back asks for a restore by hand and names its backup once, with no 'copies' sentence after the list",
              res_j[0] == 0 and len(res_j[1]) == 1 and "recovered an interrupted update: 0 file(s) put back; restore by hand: " in err_j.getvalue()
              and err_j.getvalue().count(".bak-sync-20260102-030405") == 1 and "keep.py (from keep.py.bak-sync-20260102-030405)" in err_j.getvalue() and "copies" not in err_j.getvalue() and not os.path.exists(jp_))
        err_j = io.StringIO()
        with contextlib.redirect_stderr(err_j):
            say_recovered((1, [], None))
            say_recovered((0, ["x.py"], None))
        check("with no backup list the line names the files only; a clean recovery asks for nothing",
              err_j.getvalue().count("\n") == 2 and "put back\n" in err_j.getvalue() and "restore by hand: x.py\n" in err_j.getvalue() and ".bak-sync" not in err_j.getvalue())
        err_j = io.StringIO()
        with contextlib.redirect_stderr(err_j):
            say_recovered((0, ["a.py", "b.py"], {"a.py": "a.py.bak-sync-S", "b.py": None}))
        check("the stamp goes only with a file that has a backup; an added file is to be deleted",
              err_j.getvalue() == "rotator-sync: recovered an interrupted update: 0 file(s) put back; restore by hand: a.py (from a.py.bak-sync-S), b.py (added by the update: delete it)\n")
        # a journal whose swaps all happened (no .tmp-sync left) is only deleted, and says so: silence means there was no journal
        write(os.path.join(live, "swapped.txt"), b"already in place\n")
        write_state(jp_, {"files": [[os.path.join(live, "swapped.txt"), None]]})
        err_j = io.StringIO()
        with contextlib.redirect_stderr(err_j):
            res_j = roll_back_journal(jp_)
        check("a journal with no swap left to undo is deleted, nothing is put back, and the output says so",
              res_j is None and not os.path.exists(jp_) and "no swap left to undo" in err_j.getvalue() and os.path.exists(os.path.join(live, "swapped.txt")))
        # ... but "it was removed" is only said when the delete worked: with one that fails, the warning stands alone
        write_state(jp_, {"files": [[os.path.join(live, "swapped.txt"), None]]})
        real_remove_ = os.remove
        os.remove = lambda path, *a, **k: (_ for _ in ()).throw(PermissionError("locked")) if path == jp_ else real_remove_(path, *a, **k)
        real_sleep_ = time.sleep
        time.sleep = lambda s_: None
        err_j = io.StringIO()
        try:
            with contextlib.redirect_stderr(err_j):
                res_j = roll_back_journal(jp_)
                dj_ = drop_journal(jp_)
        finally:
            os.remove, time.sleep = real_remove_, real_sleep_
        check("a journal that cannot be deleted gets the warning and no \"it was removed\"; drop_journal says False",
              res_j is None and os.path.exists(jp_) and "could not delete the update journal" in err_j.getvalue() and "it was removed" not in err_j.getvalue() and dj_ is False)
        check("drop_journal says True when the journal is gone (or never there)", drop_journal(os.path.join(live, "nope.json")) is True)
        os.remove(jp_)
        os.remove(os.path.join(live, "swapped.txt"))
        err_j = io.StringIO()
        with contextlib.redirect_stderr(err_j):
            recover(live)
        check("recovery with no journal at all prints nothing", err_j.getvalue() == "")
        # a stale journal is rolled back by a --pull itself, under the lock that pull already holds (the lock is not re-entrant)
        write(os.path.join(live, "stale-added.txt"), b"added by a killed pull\n")
        write_state(jp_, {"files": [[os.path.join(live, "stale-added.txt"), None], [os.path.join(live, "pending.txt"), None]]})   # the second was never swapped
        write(os.path.join(live, "pending.txt.tmp-sync"), b"staged by the killed pull\n")
        write(os.path.join(live, "orphan.txt.tmp-sync"), b"left by a pull killed while staging (no journal names it)\n")
        write(os.path.join(live, "b.py"), before_["b.py"])
        for n in os.listdir(live):
            if ".bak-sync-" in n:
                os.remove(os.path.join(live, n))

        # --pull: live is overwritten from the ref, each overwritten file backed up, local files untouched
        out_pl_ = io.StringIO()
        with contextlib.redirect_stdout(out_pl_):
            cmd_pull(repo, live, "HEAD", state)
        names = os.listdir(live)
        check("pull restored the files", compare(repo, live, "HEAD") == ([], []))
        check("a pull rolls back a stale journal first (and does not deadlock on its own lock)",
              not os.path.exists(os.path.join(live, "stale-added.txt")) and not os.path.exists(jp_))
        check("... and a pull removes the staged copies a killed run left, named by a journal or not",
              not any(n.endswith(".tmp-sync") for n in os.listdir(live)))
        check("pull backed up what it overwrote", sum(n.startswith("b.py.bak-sync-") for n in names) == 1
              and sum(n.startswith("a.ps1.bak-sync-") for n in names) == 1)
        stamp_pl_ = [n for n in names if n.startswith("b.py.bak-sync-")][0][len("b.py"):]
        check("... and prints that backups' stamp once, on a line of its own, for a person reading the output", out_pl_.getvalue().count("rotator-sync: replaced files were backed up as <name>" + stamp_pl_ + "\n") == 1)
        check("pull left live-only and local files", "live-only.ps1" in names and "rotator.local.json" in names)
        check("state reset after pull", load_json(state)["differing"] == [])
        # a pull whose every swap succeeded but whose journal can be neither deleted nor rewritten (os.remove and os.replace on it both fail, as a Windows handle without
        # share-delete makes them): the delete is retried, then a warning, exit 0; the next --check sees that no planned file still has its .tmp-sync (every swap happened)
        write(os.path.join(live, "b.py"), b"a local edit\n")
        real_remove, real_replace2, removes_ = os.remove, os.replace, []

        def stuck_remove(path, *a, **kw):
            if path == jp_:
                removes_.append(path)
                raise PermissionError("in use")
            return real_remove(path, *a, **kw)

        def stuck_replace(src, dst, *a, **kw):
            if dst == jp_ and os.path.exists(jp_):          # the journal's first write goes through; a rewrite of it would not
                raise PermissionError("in use")
            return real_replace2(src, dst, *a, **kw)
        os.remove, os.replace = stuck_remove, stuck_replace
        buf = io.StringIO()
        try:
            with contextlib.redirect_stderr(buf), contextlib.redirect_stdout(io.StringIO()):
                rc_j = cmd_pull(repo, live, "HEAD", state)
        finally:
            os.remove, os.replace = real_remove, real_replace2
        check("a journal that cannot be deleted after a successful pull is a warning, not a failure, and the delete was retried",
              rc_j == 0 and "warning: could not delete the update journal" in buf.getvalue() and compare(repo, live, "HEAD") == ([], []) and len(removes_) == 3)
        check("... and the warning ends with what happens to the journal", buf.getvalue().rstrip().endswith("the next --check deletes it, since no swap is left to undo")
              and os.path.exists(jp_) and load_json(jp_).get("files") and not any(n.endswith(".tmp-sync") for n in os.listdir(live)))
        write(os.path.join(live, "b.py"), b"the user edited this after the pull\n")       # so "is the file still the new content?" is the wrong question
        live_before_ = {n: open(os.path.join(live, n), "rb").read() for n in os.listdir(live) if os.path.isfile(os.path.join(live, n)) and not n.startswith(".rotator-sync.pull-journal")}
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            recover(live)
        check("the next --check deletes that journal, restores nothing and keeps the user's edit", not os.path.exists(jp_) and "no swap left to undo" in buf.getvalue() and "put back" not in buf.getvalue()
              and {n: open(os.path.join(live, n), "rb").read() for n in os.listdir(live) if os.path.isfile(os.path.join(live, n)) and not n.startswith(".rotator-sync.pull-journal")} == live_before_)
        # a journal that recovery cannot delete stops the next --pull before it stages anything (a new journal would be written over it)
        write_state(jp_, {"files": [[os.path.join(live, "b.py"), None]]})
        live_before_ = {n: open(os.path.join(live, n), "rb").read() for n in os.listdir(live) if os.path.isfile(os.path.join(live, n)) and not n.startswith(".rotator-sync.pull-journal")}
        os.remove, os.replace = stuck_remove, real_replace2
        buf = io.StringIO()
        try:
            with contextlib.redirect_stderr(buf), contextlib.redirect_stdout(io.StringIO()):
                rc_j = cmd_pull(repo, live, "HEAD", state)
        finally:
            os.remove = real_remove
        check("a --pull whose old journal cannot be deleted stops before staging, names the journal, and exits 1",
              rc_j == 1 and jp_ in buf.getvalue() and "delete it by hand" in buf.getvalue() and os.path.exists(jp_)
              and {n: open(os.path.join(live, n), "rb").read() for n in os.listdir(live) if os.path.isfile(os.path.join(live, n)) and not n.startswith(".rotator-sync.pull-journal")} == live_before_)
        os.remove(jp_)
        # a planned file still staged means that swap did not happen: rolled back (a journal an older version wrote, which also recorded hashes, is judged the same way)
        write_state(jp_, {"files": [[os.path.join(live, "stale-added.txt"), None], [os.path.join(live, "pending.txt"), None]]})
        write(os.path.join(live, "stale-added.txt"), b"x\n")
        write(os.path.join(live, "pending.txt.tmp-sync"), b"staged\n")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            recover(live)
        check("... while a journal with a planned file still staged is rolled back", not os.path.exists(jp_) and not os.path.exists(os.path.join(live, "stale-added.txt"))
              and not os.path.exists(os.path.join(live, "pending.txt.tmp-sync")) and "recovered an interrupted update" in buf.getvalue())
        # a --check given a DIFFERENT --state than the killed pull's (the dashboard's check uses its QUOTA_STATE_DIR one) still finds and rolls back the live folder's journal
        write_state(jp_, {"files": [[os.path.join(live, "stale-added.txt"), None], [os.path.join(live, "pending.txt"), None]]})
        write(os.path.join(live, "stale-added.txt"), b"x\n")
        write(os.path.join(live, "pending.txt.tmp-sync"), b"staged\n")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf), contextlib.redirect_stdout(io.StringIO()):
            cmd_check(repo, live, "HEAD", os.path.join(root, "dashboard-state", "state.json"), True)
        check("a --check under a different --state rolls back a killed pull's journal", not os.path.exists(jp_) and not os.path.exists(os.path.join(live, "stale-added.txt"))
              and not os.path.exists(os.path.join(live, "pending.txt.tmp-sync")) and "recovered an interrupted update" in buf.getvalue())
        # a pull killed before its first swap: every planned file is still staged, so none is touched and the temps and journal go
        write(os.path.join(live, "b.py"), b"print(7)\n")
        swaps.clear()

        def killing_first(src, dst, *a, **kw):
            if str(src).endswith(".tmp-sync"):
                swaps.append(dst)
                raise KeyboardInterrupt
            return real_replace(src, dst, *a, **kw)
        os.replace = killing_first
        try:
            cmd_pull(repo, live, "HEAD", state)
        except KeyboardInterrupt:
            pass
        finally:
            os.replace = real_replace
        check("a pull killed before its first swap leaves its journal and its staged copies", os.path.exists(jp_) and len(swaps) == 1
              and sum(n.endswith(".tmp-sync") for n in os.listdir(live)) >= 1 and open(os.path.join(live, "b.py"), "rb").read() == b"print(7)\n")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            recover(live)
        check("... and recovery rolls it back: the live file is untouched, temps and journal gone",
              not os.path.exists(jp_) and open(os.path.join(live, "b.py"), "rb").read() == b"print(7)\n" and not any(n.endswith(".tmp-sync") for n in os.listdir(live)))
        for n in os.listdir(live):
            if ".bak-sync-" in n:
                os.remove(os.path.join(live, n))
        # a recovery killed part-way through its own rollback: the .tmp-sync files are the record of which swaps happened, so they must outlive the restores
        kr = os.path.join(root, "killed-rollback")
        st_k = os.path.join(kr, "state.json")
        jp_k = journal_path(kr)
        k_files = [os.path.join(kr, n) for n in ("f1.py", "f2.py", "f3.py")]
        k_plan = []
        for f_ in k_files:
            write(f_, b"OLD")
            write(f_ + ".tmp-sync", b"NEW")
            k_plan.append((f_, f_ + ".bak-sync-X"))
        write_state(jp_k, {"files": k_plan})
        for f_, bak_ in k_plan[:2]:                         # f1 and f2 swapped; f3's swap never happened
            shutil.copy2(f_, bak_)
            os.replace(f_ + ".tmp-sync", f_)
        real_copy, copies_ = shutil.copy2, []

        def killing_copy(src, dst, *a, **kw):
            copies_.append(dst)
            if len(copies_) == 2:                           # recovery restores f2, then dies before f1
                raise KeyboardInterrupt
            return real_copy(src, dst, *a, **kw)
        shutil.copy2 = killing_copy
        try:
            recover(kr)
        except KeyboardInterrupt:
            pass
        finally:
            shutil.copy2 = real_copy
        check("a recovery killed part-way keeps the journal and the record of what was swapped", os.path.exists(jp_k) and len(copies_) == 2
              and any(os.path.exists(f_ + ".tmp-sync") for f_ in k_files) and not update_finished(load_json(jp_k)))
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            recover(kr)
        check("... and the next recovery finishes it: every file OLD, no temps, journal gone",
              not os.path.exists(jp_k) and all(open(f_, "rb").read() == b"OLD" for f_ in k_files)
              and not any(".tmp-sync" in n or n.endswith(".part") for n in os.listdir(kr)))

        # the ref is resolved once: a fetch moving it mid-pull does not change what --pull installs
        write(os.path.join(live, "b.py"), b"print(3)\n")
        real_git, real_compare, real_rb, moved = git, compare, repo_bytes, []

        def move(rel, data):        # another process's fetch lands a new upstream commit
            write(os.path.join(repo, "windows", rel), data)
            real_git(repo, "add", "--", "windows/" + rel)
            real_git(repo, "commit", "-q", "-m", "moved")
            moved.append(real_git(repo, "rev-parse", "HEAD").stdout.decode().strip())

        def racing_compare(*a):
            out = real_compare(*a)
            globals()["repo_bytes"] = racing_rb
            return out

        def racing_rb(*a):
            globals()["repo_bytes"] = real_rb
            move("b.py", b"print(9)\n")             # a file this pull is replacing
            return real_rb(*a)

        before = git(repo, "rev-parse", "HEAD").stdout.decode().strip()
        globals()["compare"] = racing_compare
        try:
            cmd_pull(repo, live, "HEAD", state)
        finally:
            globals().update(compare=real_compare, repo_bytes=real_rb)
        check("a fetch mid-pull: live is exactly the commit it resolved", len(moved) == 1 and compare(repo, live, before) == ([], []))
        # state updates are locked read-modify-writes through a temp file of their own: an overlapping --check keeps what another run wrote
        os.mkdir(state + ".tmp")                     # the old shared temp name, taken: a write must not depend on it
        check("state written past a taken .tmp name", cmd_check(repo, live, "HEAD", state, True) in (0, 1) and load_json(state)["checked"] > 0)
        import threading
        held = threading.Event()

        def fetch_side():                            # another run: reads the state under the lock, then writes `fetched` a moment later
            with state_lock(state):
                st_ = load_json(state)
                held.set()
                time.sleep(0.4)
                st_["fetched"] = 12345
                write_state(state, st_)
        st0 = load_json(state)
        st0.update(checked=0, ref="old")
        write_state(state, st0)
        th = threading.Thread(target=fetch_side)
        th.start()
        held.wait(5)
        record(repo, live, "HEAD", state)            # the dashboard's --check meanwhile
        th.join()
        st = load_json(state)
        check("an overlapping --check neither loses the other run's write nor its own result", st["fetched"] == 12345 and st["checked"] > 0 and st["ref"].startswith("HEAD "))
        # --check normally skips a fetch made less than FETCH_EVERY ago; --fetch (the dashboard's Check now) fetches regardless
        import types
        # Exercise the real origin gate against the temporary repository before mocking fetch.
        git(repo, "remote", "add", "origin", "https://github.com/example/agent-dashboard.git")
        for mode in ("--pull", "--check"):
            error = io.StringIO()
            with contextlib.redirect_stderr(error):
                rc = main([mode, "--repo", repo, "--live", live, "--ref", "HEAD", "--state", os.path.join(root, "origin-check.json")])
            check("an unrelated origin is refused before " + mode, rc == 3 and "expected origin" in error.getvalue() and "example/" not in error.getvalue())
        git(repo, "remote", "set-url", "origin", "https://github.com/EliePoltorak/agent-dashboard.git")
        fetches, real_git, real_remote = [], git, is_remote_ref
        globals().update(is_remote_ref=lambda r, ref: True,
                         git=lambda r, *a, **k: (fetches.append(a), types.SimpleNamespace(returncode=0, stderr=b""))[1] if a[:1] == ("fetch",) else real_git(r, *a, **k))
        try:
            st_f = os.path.join(root, "fetch-state.json")
            write_state(st_f, {"fetched": int(time.time())})                 # fetched just now
            cmd_check(repo, live, "HEAD", st_f, True)
            check("an unforced --check skips the fetch made a moment ago", fetches == [])
            cmd_check(repo, live, "HEAD", st_f, True, fetch=True)
            check("a forced --check fetches even so", fetches == [("fetch", "origin")])
            main(["--check", "--quiet", "--fetch", "--repo", repo, "--live", live, "--ref", "HEAD", "--state", st_f])
            check("--check --fetch on the command line forces it", len(fetches) == 2)
            main(["--check", "--quiet", "--repo", repo, "--live", live, "--ref", "HEAD", "--state", st_f])
            check("--check alone on the command line still skips it", len(fetches) == 2)
            st_n = os.path.join(root, "nofetch-state.json")
            write_state(st_n, {"fetched": 777})                                # a fetch is long due
            n0_ = len(fetches)
            main(["--check", "--quiet", "--no-fetch", "--repo", repo, "--live", live, "--ref", "HEAD", "--state", st_n])
            check("--check --no-fetch never fetches, even when the last fetch is old, and still compares", len(fetches) == n0_ and load_json(st_n)["checked"] > 0 and load_json(st_n)["fetched"] == 777)
            cmd_check(repo, live, "HEAD", st_n, True, fetch=True, no_fetch=True)
            check("--no-fetch wins over a forced fetch in cmd_check", len(fetches) == n0_)
            try:
                with contextlib.redirect_stderr(io.StringIO()):
                    main(["--check", "--fetch", "--no-fetch", "--repo", repo, "--live", live, "--ref", "HEAD", "--state", st_n])
                both_ = 0
            except SystemExit as e:
                both_ = e.code
            check("--fetch and --no-fetch together are refused (argparse exit 2)", both_ == 2)
            main(["--check", "--quiet", "--repo", repo, "--live", live, "--ref", "HEAD", "--state", st_n])
            check("an ordinary --check with an old fetch still fetches", len(fetches) == n0_ + 1)
            # a forced fetch that fails (GitHub unreachable) is written to the state, short and without the URL's credentials; a successful one clears it
            fail_ = types.SimpleNamespace(returncode=128, stderr=b"fatal: unable to access 'https://user:secrettoken@github.com/x/y.git/': Could not resolve host: github.com\n")
            globals().update(git=lambda r, *a, **k: fail_ if a[:1] == ("fetch",) else real_git(r, *a, **k))
            st_x = os.path.join(root, "fetch-fail-state.json")
            write_state(st_x, {"fetched": 777})
            with contextlib.redirect_stderr(io.StringIO()):
                cmd_check(repo, live, "HEAD", st_x, True)                    # an unforced check, due (fetched is old): it fetches, the fetch fails, and that is recorded too
                st0_ = load_json(st_x)
                time.sleep(1.1)                                              # fetchFailedAt is whole seconds
                cmd_check(repo, live, "HEAD", st_x, True, fetch=True)
            st1_ = load_json(st_x)
            check("an unforced --check whose fetch fails records it too (the ordinary offline case: the sampler's own check)",
                  st0_.get("fetchFailed") is True and "Could not resolve host" in st0_.get("fetchError", "") and st0_["fetched"] == 777 and abs(st0_.get("fetchFailedAt", 0) - time.time()) < 60)
            check("a later failed attempt moves fetchFailedAt (it is the latest attempt, not the first failure)", st1_["fetchFailedAt"] > st0_["fetchFailedAt"])
            check("a failed forced fetch records fetchFailed and a short scrubbed error, and keeps `fetched`",
                  st1_.get("fetchFailed") is True and "Could not resolve host" in st1_.get("fetchError", "") and "secrettoken" not in st1_["fetchError"] and len(st1_["fetchError"]) <= 200
                  and st1_["fetched"] == 777 and st1_["checked"] > 0 and abs(st1_.get("fetchFailedAt", 0) - time.time()) < 60)
            # a recorded failure makes the next UNFORCED check fetch again, however recent the last good fetch was; a success clears it
            write_state(st_x, dict(st1_, fetched=int(time.time())))
            tried_ = []
            globals().update(git=lambda r, *a, **k: (tried_.append(a), fail_)[1] if a[:1] == ("fetch",) else real_git(r, *a, **k))
            with contextlib.redirect_stderr(io.StringIO()):
                cmd_check(repo, live, "HEAD", st_x, True)
            check("fetchFailed makes the next unforced check retry the fetch although `fetched` is recent (and a failed retry leaves it recorded)", tried_ == [("fetch", "origin")] and load_json(st_x).get("fetchFailed") is True)
            retried_ = []
            globals().update(git=lambda r, *a, **k: (retried_.append(a), types.SimpleNamespace(returncode=0, stderr=b""))[1] if a[:1] == ("fetch",) else real_git(r, *a, **k))
            cmd_check(repo, live, "HEAD", st_x, True)
            st3_ = load_json(st_x)
            check("... and its success clears fetchFailed, fetchError and fetchFailedAt", retried_ == [("fetch", "origin")] and not ({"fetchFailed", "fetchError", "fetchFailedAt"} & set(st3_)))
            write_state(st_x, {"fetched": 777, "fetchFailed": True, "fetchError": "x", "fetchFailedAt": 5})
            globals().update(git=lambda r, *a, **k: fail_ if a[:1] == ("fetch",) else real_git(r, *a, **k))
            globals().update(git=lambda r, *a, **k: (fetches.append(a), types.SimpleNamespace(returncode=0, stderr=b""))[1] if a[:1] == ("fetch",) else real_git(r, *a, **k))
            cmd_check(repo, live, "HEAD", st_x, True, fetch=True)
            st2_ = load_json(st_x)
            check("a successful fetch clears fetchFailed", "fetchFailed" not in st2_ and "fetchError" not in st2_ and st2_["fetched"] > 777)
        finally:
            globals().update(is_remote_ref=real_remote, git=real_git)
        # short_error: what a git failure leaves in the drift file and on the page
        se_ = short_error("fatal: unable to access 'https://user:pa@ss@github.com/x/y.git/': Could not resolve host: github.com")
        check("short_error: a password holding @ leaves no part of the credentials", "ss@" not in se_ and "user" not in se_ and "pa@" not in se_ and "https://github.com/x/y.git/" in se_)
        se_ = short_error("fatal: unable to access 'https://github.com/x/y.git/?access_token=abc123&x=1&password=hunter2': The requested URL returned error: 403")
        check("short_error: token and password values in a query string go, the rest stays", "abc123" not in se_ and "hunter2" not in se_ and "access_token=[redacted]" in se_ and "x=1" in se_ and "403" in se_)
        se_ = short_error("fatal: unable to access 'https://gitlab.example/x/y.git/?private-token=abc1&Api-Key=K2&client-secret=cs3&x-access-token=at4&a=1': 403")
        check("short_error: hyphenated names (private-token=, api-key=, client-secret=, x-access-token=) are redacted too, other parameters stay",
              not any(v in se_ for v in ("abc1", "K2", "cs3", "at4")) and "private-token=[redacted]" in se_ and "Api-Key=[redacted]" in se_ and "client-secret=[redacted]" in se_ and "x-access-token=[redacted]" in se_ and "a=1" in se_)
        se_ = short_error("fatal: unable to access 'https://gitlab.example/x/y.git/?private_token=abc123&a=1&api_key=SECRET1&client_secret=s3cr3t&API_KEY=UP&apikey=ak9&token=t0': 403")
        check("short_error: private_token=, api_key=, apikey=, client_secret= (any case) are redacted too, other parameters stay",
              not any(v in se_ for v in ("abc123", "SECRET1", "s3cr3t", "=UP", "ak9", "t0'")) and "private_token=[redacted]" in se_ and "api_key=[redacted]" in se_ and "client_secret=[redacted]" in se_
              and "API_KEY=[redacted]" in se_ and "apikey=[redacted]" in se_ and "token=[redacted]" in se_ and "a=1" in se_)
        home_ = os.path.expanduser("~")
        probe_ = "fatal: detected dubious ownership in repository at '%s/clone'" % home_.replace("\\", "/")
        se_ = short_error(probe_ + "\n\tgit config --global --add safe.directory %s" % home_.replace("/", "\\") + "\\clone")
        check("short_error: the user's home folder is written as ~, in either slash style, and both of the last two lines are kept", home_ not in se_ and home_.replace("\\", "/") not in se_ and "'~/clone'" in se_ and "safe.directory ~\\clone" in se_)
        check("short_error: the home folder is replaced whatever its case", home_.upper() not in short_error("at " + home_.upper() + "/x") and short_error("at " + home_.upper() + "/x") == "at ~/x")
        se_ = short_error("remote: some noise\ngit@github.com: Permission denied (publickey).\nfatal: Could not read from remote repository.\n\n")
        check("short_error: an ssh failure keeps its last two lines, cause included", se_ == "git@github.com: Permission denied (publickey). fatal: Could not read from remote repository.")
        check("short_error: capped at 200, and an empty error still says something", len(short_error("x " * 300)) == 200 and short_error("") == "it gave no reason" and len(short_error("a/" * 120)) <= 200)
        # roll_back of an added file (backup None) must not remove a relative "None.part" from the working directory
        cwd_, nd = os.getcwd(), os.path.join(root, "nonepart")
        write(os.path.join(nd, "None.part"), b"unrelated")
        os.chdir(nd)
        try:
            roll_back([(os.path.join(nd, "added.txt"), None)])
        finally:
            os.chdir(cwd_)
        check("roll_back of an added file leaves an unrelated None.part alone", os.path.exists(os.path.join(nd, "None.part")))
        # running from inside the clone: --pull is refused, --check reports no drift
        check("the clone's own windows/ folder is inside the clone", inside_repo(os.path.join(repo, "windows"), repo) and inside_repo(repo, repo)
              and not inside_repo(live, repo) and not inside_repo(repo + "-other", repo))
        st_in = os.path.join(root, "in-state.json")
        write(os.path.join(repo, "windows", "b.py"), b"print(1)\n")        # the working tree differs from the committed b.py: not drift
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_in = main(["--check", "--repo", repo, "--live", os.path.join(repo, "windows"), "--state", st_in])
        check("--check inside the clone says to use git pull and reports no drift", rc_in == 0 and "git pull" in buf.getvalue()
              and load_json(st_in)["differing"] == [])
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            rc_in = main(["--pull", "--repo", repo, "--live", os.path.join(repo, "windows"), "--state", st_in])
        check("--pull inside the clone is refused and changes nothing", rc_in == 1 and "git pull" in buf.getvalue()
              and open(os.path.join(repo, "windows", "b.py"), "rb").read() == b"print(1)\n")
        # a relative --live reaches the pull (and so the journal) as an absolute path
        seen_, keep_cp, cwd_ = [], cmd_pull, os.getcwd()
        globals()["cmd_pull"] = lambda r, lv, *a: seen_.append(lv) or 0
        os.chdir(root)
        try:
            main(["--pull", "--repo", repo, "--live", os.path.relpath(live, root), "--state", st_in])
        finally:
            os.chdir(cwd_)
            globals()["cmd_pull"] = keep_cp
        check("a relative --live is made absolute before it is journalled", bool(seen_) and os.path.isabs(seen_[0]) and os.path.samefile(seen_[0], live))
        # a pull that replaces a dashboard file says to restart the dashboard
        repo2, live2, st2 = (os.path.join(root, n) for n in ("repo2", "live2", "state2.json"))
        os.makedirs(repo2)
        git(repo2, "init", "-q")
        for k_, v_ in (("user.name", "Self Test"), ("user.email", "selftest@example.com"), ("commit.gpgsign", "false"), ("core.autocrlf", "false")):
            git(repo2, "config", k_, v_)
        write(os.path.join(repo2, "windows", "usage-history.py"), b"new\n")
        write(os.path.join(repo2, "windows", "other.ps1"), b"o\n")
        git(repo2, "add", "--", "windows/usage-history.py", "windows/other.ps1")
        git(repo2, "commit", "-q", "-m", "init")
        write(os.path.join(live2, "usage-history.py"), b"old\n")
        write(os.path.join(live2, "other.ps1"), b"o\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_2 = cmd_pull(repo2, live2, "HEAD", st2)
        check("a pull that replaces usage-history.py names the dashboard task to restart", rc_2 == 0 and DASHBOARD_TASK in buf.getvalue())
        write(os.path.join(live2, "other.ps1"), b"changed\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cmd_pull(repo2, live2, "HEAD", st2)
        check("... and one that replaces only other files does not", "restart" not in buf.getvalue() and INSTALL_FILE not in buf.getvalue())
        write(os.path.join(repo2, "windows", INSTALL_FILE), b"i\n")
        git(repo2, "add", "--", "windows/" + INSTALL_FILE)
        git(repo2, "commit", "-q", "-m", "installer")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cmd_pull(repo2, live2, "HEAD", st2)
        check("ps_quote makes a literal PowerShell string", ps_quote("C:\\a $b`c'd\u2018\u2019\u201a\u201be") == "'C:\\a $b`c''d\u2018\u2018\u2019\u2019\u201a\u201a\u201b\u201be'")
        check("a pull that only adds the installer does not say to re-run it", "added" in buf.getvalue() and "re-run" not in buf.getvalue())
        globals()["task_dir"] = lambda: (DASHBOARD_TASK, live2)
        write(os.path.join(live2, INSTALL_FILE), b"old\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cmd_pull(repo2, live2, "HEAD", st2)
        out_ = buf.getvalue()
        check("a pull that replaces the installer says to re-run it, and that a re-run keeps the task's port and state folder (-Port and QUOTA_STATE_DIR only change them)",
              "re-run" in out_ and ps_quote(os.path.join(live2, INSTALL_FILE)) in out_ and "keeps the task's port and state folder" in out_ and "-Port" in out_ and "QUOTA_STATE_DIR" in out_ and "same -Port" not in out_ and "restart" not in out_)
        # only the page (template / usage-sim.js) replaced: already live, no restart; the server file as well: restart
        write(os.path.join(repo2, "windows", "usage-dashboard.template.html"), b"t\n")
        write(os.path.join(repo2, "windows", "usage-sim.js"), b"s\n")
        git(repo2, "add", "--", "windows/usage-dashboard.template.html", "windows/usage-sim.js")
        git(repo2, "commit", "-q", "-m", "page")
        write(os.path.join(live2, "usage-dashboard.template.html"), b"old\n")
        write(os.path.join(live2, "usage-sim.js"), b"old\n")
        write(os.path.join(live2, "usage-history.py"), b"new\n")
        write(os.path.join(live2, "other.ps1"), b"o\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_3 = cmd_pull(repo2, live2, "HEAD", st2)
        check("a pull that replaces only the page says to reload open windows, and to restart only if an earlier server update still needs a restart",
              rc_3 == 0 and "reload any open dashboard windows" in buf.getvalue() and "changed in an earlier pull" in buf.getvalue() and "restart it now" not in buf.getvalue()
              and "re-run usage-app-install.ps1" not in buf.getvalue())
        write(os.path.join(live2, "usage-dashboard.template.html"), b"old\n")
        write(os.path.join(live2, "usage-history.py"), b"old\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cmd_pull(repo2, live2, "HEAD", st2)
        check("... and one that replaces the server file too says to restart, and to reload open windows", "restart it now" in buf.getvalue() and "reload any open dashboard windows" in buf.getvalue()
              and "changed in an earlier pull" not in buf.getvalue())
        # dashboard_settings.py is server code too (restart); settings.js is page code (reload only)
        write(os.path.join(repo2, "windows", "dashboard_settings.py"), b"ds\n")
        write(os.path.join(repo2, "windows", "settings.js"), b"js\n")
        git(repo2, "add", "--", "windows/dashboard_settings.py", "windows/settings.js")
        git(repo2, "commit", "-q", "-m", "settings")
        write(os.path.join(live2, "dashboard_settings.py"), b"old\n")
        write(os.path.join(live2, "settings.js"), b"old\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cmd_pull(repo2, live2, "HEAD", st2)
        check("a pull that replaces dashboard_settings.py says to restart the dashboard", "restart it now" in buf.getvalue() and DASHBOARD_TASK in buf.getvalue())
        write(os.path.join(live2, "settings.js"), b"old\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cmd_pull(repo2, live2, "HEAD", st2)
        check("... and one that replaces only settings.js says to reload, not to restart", "reload any open dashboard windows" in buf.getvalue() and "restart it now" not in buf.getvalue())
        # #58 item 4: server files and the installer replaced together -> one instruction (re-run the installer), not a restart and then a re-run
        write(os.path.join(live2, "usage-history.py"), b"old\n")
        write(os.path.join(live2, INSTALL_FILE), b"old\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cmd_pull(repo2, live2, "HEAD", st2)
        out_ = buf.getvalue()
        check("#58 server files and the installer replaced together: only the installer line, which says the re-run restarts the dashboard too",
              "restart it now" not in out_ and not [x for x in out_.splitlines() if x.startswith("rotator-sync: the usage dashboard's files changed")] and "also restarts the dashboard" in out_ and "reload any open dashboard windows" in out_)
        # #58 item 3: the task runs from this folder -> as before, no condition; from another -> no re-run instruction for this folder
        os.makedirs(os.path.join(root, "elsewhere"), exist_ok=True)
        gone_ = os.path.join(root, "gone")
        odd_ = "C:\\Agent ?ashboard"
        multiline_ = odd_ + "\u2028another fragment"
        for where_, want_, shown_ in ((live2, "here", live2), (os.path.join(root, "elsewhere"), "elsewhere", None),
                                      (None, "unknown", None), (gone_, "unknown", gone_), (odd_, "unknown", odd_),
                                      (multiline_, "unknown", odd_ + r"\u2028another fragment")):
            globals()["task_dir"] = lambda w=where_: (DASHBOARD_TASK, w)
            write(os.path.join(live2, INSTALL_FILE), b"old\n")
            write(os.path.join(live2, "dashboard_settings.py"), b"old\n")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cmd_pull(repo2, live2, "HEAD", st2)
            out_ = buf.getvalue()
            check("#58 server and installer (%s): exactly one installer notice, no separate server notice" % want_,
                  out_.count("rotator-sync: the dashboard installer changed") == 1 and "rotator-sync: the usage dashboard's files changed" not in out_)
            if want_ == "unknown":
                expected_ = 'The reported folder "%s" is unverified.' % shown_ if shown_ is not None else None
                check("#58 a missing or mis-decoded task folder is named only as unverified when available, never as another folder",
                      "not this folder" not in out_ and "registered folder could not be verified" in out_ and DASHBOARD_TASK in out_ and "pwsh -File" not in out_
                      and (expected_ in out_ if expected_ is not None else "The reported folder" not in out_)
                      and "verified, updated folder restarts the dashboard on the new server files; then reload any open dashboard windows" in out_)
            elif want_ == "here":
                check("#58 the task runs from this folder: re-run named, no condition", "re-run" in out_ and "could not be read" not in out_ and "not this folder" not in out_)
            else:
                check("#58 the task runs from another folder: keep the local installer off limits and explain restart/reload in that folder",
                      "pwsh -File" not in out_ and "runs from %s, not this folder" % where_ in out_
                      and "leave this folder's installer alone" in out_ and "update that folder instead" in out_
                      and "verified, updated folder restarts the dashboard on the new server files; then reload any open dashboard windows" in out_)
        from unittest import mock
        with mock.patch.dict(os.environ, {"ROTATOR_TEST_FOLDER": "elsewhere"}):
            literal_ = os.path.join(root, "$ROTATOR_TEST_FOLDER")
            globals()["task_dir"] = lambda: (DASHBOARD_TASK, literal_)
            check("#58 a literal $NAME must not silently select an existing task folder from the environment",
                  task_here(os.path.join(root, "elsewhere")) == (None, literal_, DASHBOARD_TASK))
        def dashboard_xml(script, cwd, command="C:\\Python\\pythonw.exe", extra=""):
            from xml.sax.saxutils import escape
            return ('<Task xmlns="%s"><Actions><Exec><Command>%s</Command>'
                    '<Arguments>&quot;%s&quot; --serve --port 8010</Arguments><WorkingDirectory>%s</WorkingDirectory>'
                    '</Exec>%s</Actions></Task>' % (TASK_NS[1:-1], escape(command), escape(script), escape(cwd), extra))

        # A copied/editable task may have different Action arguments and working directory. Only the former links it to an installer.
        primary_ = dashboard_xml("C:\\Real & $Literal 雪\\usage-history.py", "C:\\Stale")
        legacy_ = dashboard_xml("D:\\Legacy dashboard\\usage-history.py", "C:\\Stale")
        check("the actual namespaced script path wins over a stale WorkingDirectory and survives Unicode and XML escaping",
              dashboard_script_dir(primary_) == "C:\\Real & $Literal 雪")
        check("the WorkingDirectory is not evidence if the script is relative, another script, variable-based, or there are multiple actions",
              all(dashboard_script_dir(x) is None for x in (
                  dashboard_xml("usage-history.py", "C:\\Stale"),
                  dashboard_xml("C:\\Stale\\other.py", "C:\\Stale"),
                  dashboard_xml("C:\\%USERPROFILE%\\usage-history.py", "C:\\Stale"),
                  dashboard_xml("C:\\Stale\\usage-history.py", "C:\\Stale", extra="<Exec/>"),
                  dashboard_xml("C:\\Stale\\usage-history.py", "C:\\Stale", command="cmd.exe"), "<Task>")))
        for current_, name_, dir_, calls_ in (
                ((primary_, False), DASHBOARD_TASK, "C:\\Real & $Literal 雪", [DASHBOARD_TASK]),
                ((None, True), LEGACY_DASHBOARD_TASK, "D:\\Legacy dashboard", [DASHBOARD_TASK, LEGACY_DASHBOARD_TASK]),
                ((None, False), DASHBOARD_TASK, None, [DASHBOARD_TASK]),
                (("<Task>", False), DASHBOARD_TASK, None, [DASHBOARD_TASK])):
            tried_ = []

            def fake_task_xml(name):
                tried_.append(name)
                return current_ if name == DASHBOARD_TASK else (legacy_, False)

            with mock.patch.dict(globals(), task_xml=fake_task_xml):
                got_ = real_task_dir()
            check("dashboard lookup prefers the current name and falls back only on a missing result: " + repr((name_, calls_)),
                  got_ == (name_, dir_) and tried_ == calls_)
        # Check the subprocess reply contract separately from Scheduler itself.
        # A process error, malformed reply, or another GetTask HRESULT cannot be read as absence.
        task_reply_cases = (
            (0, b"MISSING\r\n", (None, True)),
            (0, b"ERROR lookup HRESULT -2147024891\r\n", (None, False)),   # access denied
            (0, b"ERROR connect HRESULT -2147024894\r\n", (None, False)),  # wrong stage, even with file-not-found
            (1, b"MISSING\r\n", (None, False)),
            (0, b"XML /w==\r\n", (None, False)),                         # invalid UTF-8
            (0, b"XML " + base64.b64encode(primary_.encode("utf-8")), (primary_, False)),
        )
        for rc_, stdout_, expected_ in task_reply_cases:
            with mock.patch.object(os, "name", "nt"), mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], rc_, stdout_, b"")):
                observed_ = task_xml(DASHBOARD_TASK)
            check("only a successful, explicit Scheduler reply supplies XML or proves absence: " + repr((rc_, stdout_[:18])), observed_ == expected_)
        if os.name == "nt":
            import uuid
            reason_ = []
            got_ = task_xml("rotator-sync-selftest-" + uuid.uuid4().hex, diagnostics=reason_)
            check("Windows Scheduler reports a unique, unregistered task as missing (read-only)"
                  + ("; " + reason_[0] if reason_ else ""), got_ == (None, True))
        globals()["task_dir"] = lambda: (LEGACY_DASHBOARD_TASK, os.path.join(root, "elsewhere"))
        write(os.path.join(live2, INSTALL_FILE), b"old\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cmd_pull(repo2, live2, "HEAD", st2)
        check("an elsewhere notice names the actual legacy task, without telling the reader to re-register it elsewhere",
              LEGACY_DASHBOARD_TASK in buf.getvalue() and "not this folder" in buf.getvalue() and "pwsh -File" not in buf.getvalue())
        # A page notice must not revive a re-run instruction for the wrong task folder.
        for where_ in (live2, os.path.join(root, "elsewhere")):
            globals()["task_dir"] = lambda w=where_: (DASHBOARD_TASK, w)
            write(os.path.join(live2, INSTALL_FILE), b"old\n")
            write(os.path.join(live2, "settings.js"), b"old\n")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cmd_pull(repo2, live2, "HEAD", st2)
            out_ = buf.getvalue()
            check("#58 page and installer: one installer notice, no conflicting page notice",
                  out_.count("rotator-sync: the dashboard installer changed") == 1 and "changed in an earlier pull" not in out_)
            if where_ == live2:
                check("#58 page and installer in the task folder: re-run and reload", "pwsh -File" in out_ and "reload any open dashboard windows" in out_)
            else:
                check("#58 page and installer outside the task folder: no re-run", "re-run" not in out_ and "pwsh -File" not in out_ and "not this folder" in out_)
                write(os.path.join(live2, "usage-history.py"), b"old\n")
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    cmd_pull(repo2, live2, "HEAD", st2)
                out_ = buf.getvalue()
                check("#58 server alone outside the task folder still names the other folder",
                      "rotator-sync: the usage dashboard's files changed" in out_ and "runs from %s, not this folder" % where_ in out_ and "pwsh -File" not in out_)
        globals()["task_dir"] = lambda: (DASHBOARD_TASK, None)
        # #58 item 2: the drift state is recorded before any output, so a print that fails leaves a finished pull recorded
        write(os.path.join(live2, "other.ps1"), b"changed again\n")
        os.remove(st2)

        class Unprintable(io.StringIO):
            def write(self, s_):
                raise UnicodeEncodeError("charmap", s_, 0, 1, "cannot encode")
        try:
            with contextlib.redirect_stdout(Unprintable()):
                cmd_pull(repo2, live2, "HEAD", st2)
        except UnicodeEncodeError:
            pass
        check("#58 a pull whose output cannot be printed still recorded its drift state", load_json(st2).get("differing") == [])
        # ... and a record that fails after the swap still prints what was installed, then fails
        write(os.path.join(live2, "other.ps1"), b"changed once more\n")
        real_record, buf, raised_, asked_ = record, io.StringIO(), None, []
        globals()["record"] = lambda *a_: (_ for _ in ()).throw(OSError("state locked"))
        globals()["task_dir"] = lambda: asked_.append(True)
        try:
            with contextlib.redirect_stdout(buf):
                cmd_pull(repo2, live2, "HEAD", st2)
        except OSError as e_:
            raised_ = e_
        finally:
            globals()["record"] = real_record
        check("#58 a record that fails after the swap still prints the installed files, then raises", "replaced other.ps1" in buf.getvalue())
        check("... and the failure is not swallowed", str(raised_) == "state locked")
        check("#58 a pull that changes neither the installer nor the server files never queries the task", asked_ == [])
        # The real git() raises SystemExit when a post-swap repo read fails.
        affected_ = os.path.join(live2, "usage-history.py")
        expected_ = repo_bytes(repo2, "HEAD", "usage-history.py")
        write(affected_, b"old server before post-swap read fixture\n")
        real_run_, buf, raised_ = subprocess.run, io.StringIO(), None
        globals()["task_dir"] = lambda: (DASHBOARD_TASK, live2)

        def fail_post_swap_read_(argv, *a_, **kw_):
            if argv[:6] == ["git", "-C", repo2, "ls-tree", "-r", "--name-only"]:
                with open(affected_, "rb") as fh:
                    if fh.read() == expected_:
                        return subprocess.CompletedProcess(argv, 128, b"", b"simulated post-swap read failure")
            return real_run_(argv, *a_, **kw_)

        with mock.patch.object(subprocess, "run", side_effect=fail_post_swap_read_), contextlib.redirect_stdout(buf):
            try:
                cmd_pull(repo2, live2, "HEAD", st2)
            except SystemExit as e_:
                raised_ = e_
        check("#58 a post-swap Git read failure still reports the installed server and the restart, then exits with the original error",
              "replaced usage-history.py" in buf.getvalue() and "restart it now" in buf.getvalue()
              and raised_ is not None and str(raised_.code).startswith("git ls-tree -r --name-only ")
              and str(raised_.code).endswith(" failed: simulated post-swap read failure"))
        with open(affected_, "rb") as fh:
            check("#58 the post-swap Git read failure does not restore a server file that was already installed", fh.read() == expected_)
        globals()["task_dir"] = lambda: (DASHBOARD_TASK, None)
        check("#58 main() makes stdout and stderr replace what the console cannot encode", 'stream.reconfigure(errors="backslashreplace")' in __import__("inspect").getsource(main))
        # the drift state carries the git blob ids of the server files at the commit it was compared with (the dashboard keys its hold on a commit whose server code would not start on them)
        bl_ = {n_: git(repo2, "rev-parse", "HEAD:windows/" + n_).stdout.decode().strip() for n_ in SERVER_FILES}
        check("the drift state records the blob ids of the server files at the ref", load_json(st2).get("serverBlobs") == bl_ and all(re.fullmatch(r"[0-9a-f]{40}", v_) for v_ in bl_.values()))
        check("... null for a server file the commit does not have", server_blobs(repo2, "HEAD~2") == {"usage-history.py": bl_["usage-history.py"], "dashboard_settings.py": None})
        write(os.path.join(repo2, "windows", "other.ps1"), b"o2\n")
        git(repo2, "add", "--", "windows/other.ps1")
        git(repo2, "commit", "-q", "-m", "other only")
        check("a commit that leaves the server files alone has the same blob ids", server_blobs(repo2, "HEAD") == bl_)
        write(os.path.join(repo2, "windows", "usage-history.py"), b"newer\n")
        git(repo2, "add", "--", "windows/usage-history.py")
        git(repo2, "commit", "-q", "-m", "server changes")
        check("... one that changes a server file has a different id for it", server_blobs(repo2, "HEAD")["usage-history.py"] != bl_["usage-history.py"] and server_blobs(repo2, "HEAD")["dashboard_settings.py"] == bl_["dashboard_settings.py"])
        check("a git failure is not 'path not in commit': server_blobs gives None for an unknown ref", server_blobs(repo2, "no-such-ref") is None)
        write(st2 + ".fail", json.dumps({"serverBlobs": {"usage-history.py": "old"}}).encode())
        real_blobs_ = server_blobs
        globals()["server_blobs"] = lambda repo_, ref_: None
        try:
            record(repo2, live2, "HEAD", st2 + ".fail")
        finally:
            globals()["server_blobs"] = real_blobs_
        check("record() leaves serverBlobs out (and drops an older one) when git failed", "serverBlobs" not in load_json(st2 + ".fail") and "differing" in load_json(st2 + ".fail"))
        check("a check records them (--check)", cmd_check(repo2, live2, "HEAD", st2, True) in (0, 1) and load_json(st2)["serverBlobs"] == server_blobs(repo2, "HEAD"))
        # a failed pull whose rollback fails too lists each file like the recovered line: a replaced file with the backup to restore it from, an added one to be deleted
        repo3, live3, st3 = (os.path.join(root, n) for n in ("repo3", "live3", "state3.json"))
        os.makedirs(repo3)
        git(repo3, "init", "-q")
        for k_, v_ in (("user.name", "Self Test"), ("user.email", "selftest@example.com"), ("commit.gpgsign", "false"), ("core.autocrlf", "false")):
            git(repo3, "config", k_, v_)
        for n_ in ("a.py", "usage-history.py", "y.py"):
            write(os.path.join(repo3, "windows", n_), b"new\n")
        git(repo3, "add", "--", "windows/a.py", "windows/usage-history.py", "windows/y.py")
        git(repo3, "commit", "-q", "-m", "init")
        for n_ in ("usage-history.py", "y.py"):
            write(os.path.join(live3, n_), b"old\n")
        real_replace3, real_copy3, real_remove3, n_sw_ = os.replace, shutil.copy2, os.remove, []

        def replace3(src, dst):
            if str(src).endswith(".tmp-sync"):
                n_sw_.append(dst)
                if len(n_sw_) == 3:
                    raise PermissionError("in use")
            return real_replace3(src, dst)

        def copy3(src, dst, *a, **k):
            if str(dst).endswith(".restore-sync"):
                raise PermissionError("locked")
            return real_copy3(src, dst, *a, **k)

        def remove3(path, *a, **k):
            if os.path.basename(str(path)) == "a.py":
                raise PermissionError("locked")
            return real_remove3(path, *a, **k)
        os.replace, shutil.copy2, os.remove = replace3, copy3, remove3
        err3 = io.StringIO()
        try:
            with contextlib.redirect_stderr(err3):
                rc_f = cmd_pull(repo3, live3, "HEAD", st3)
        finally:
            os.replace, shutil.copy2, os.remove = real_replace3, real_copy3, real_remove3
        line3 = [x for x in err3.getvalue().splitlines() if "could not be put back" in x]
        bak3 = [n_ for n_ in os.listdir(live3) if n_.startswith("usage-history.py.bak-sync-")]
        check("a failed pull's list of files it could not put back names each file's backup (and an added file's deletion), not one stamp for all",
              rc_f == 1 and len(line3) == 1 and len(bak3) == 1 and "restore by hand: " in line3[0] and "copies" not in line3[0]
              and "usage-history.py (from %s)" % bak3[0] in line3[0] and "a.py (added by the update: delete it)" in line3[0])
        # CI gate: only a commit whose `test` and `relaunch` runs (github-actions) concluded success is installed; anything else installs nothing and says why.
        def run_(name, status="completed", conclusion="success", app=CI_APP):
            return {"name": name, "status": status, "conclusion": conclusion if status == "completed" else None, "app": {"slug": app}}
        sha_ = "0123456789abcdef0123456789abcdef01234567"

        def gate_(answer):
            def fake(sha):
                if isinstance(answer, Exception):
                    raise answer
                return answer
            globals()["ci_runs"] = fake
            try:
                return ci_gate(sha_)
            finally:
                globals()["ci_runs"] = lambda sha: ci_ok
        check("CI gate: both checks passed -> install", gate_({"check_runs": [run_("test"), run_("relaunch")]}) is None)
        check("CI gate: a check still running -> waiting, naming the short sha",
              gate_({"check_runs": [run_("test"), run_("relaunch", "in_progress")]}) == "waiting for CI on 0123456 (relaunch: in_progress)")
        check("CI gate: a failed check -> CI failed, even while the other still runs",
              gate_({"check_runs": [run_("test", conclusion="failure"), run_("relaunch", "queued")]}) == "CI failed on 0123456 (test: failure)")
        check("CI gate: cancelled or skipped is not a pass", gate_({"check_runs": [run_("test"), run_("relaunch", conclusion="cancelled")]}).startswith("CI failed on 0123456"))
        check("CI gate: a check with no run yet -> waiting", gate_({"check_runs": [run_("test")]}) == "waiting for CI on 0123456 (relaunch: not started)")
        check("CI gate: no runs at all -> waiting", gate_({"total_count": 0, "check_runs": []}).startswith("waiting for CI on 0123456"))
        check("CI gate: a same-named success from another app does not count",
              gate_({"check_runs": [run_("test"), run_("relaunch", app="someone-elses-app")]}) == "waiting for CI on 0123456 (relaunch: not started)")
        check("... and another app's same-named failure does not block",
              gate_({"check_runs": [run_("test"), run_("relaunch"), run_("relaunch", conclusion="failure", app="someone-elses-app")]}) is None)
        check("CI gate: the network failing -> could not check, nothing installed",
              gate_(OSError("unreachable")).startswith("could not check CI for 0123456 (OSError: unreachable"))
        check("CI gate: an answer without check_runs (an API error body) -> could not check",
              gate_({"message": "API rate limit exceeded"}).startswith("could not check CI for 0123456"))
        repo4, live4, st4 = (os.path.join(root, n) for n in ("repo4", "live4", "state4.json"))
        os.makedirs(repo4)
        git(repo4, "init", "-q")
        for k_, v_ in (("user.name", "Self Test"), ("user.email", "selftest@example.com"), ("commit.gpgsign", "false"), ("core.autocrlf", "false")):
            git(repo4, "config", k_, v_)
        write(os.path.join(repo4, "windows", "g.py"), b"new\n")
        git(repo4, "add", "--", "windows/g.py")
        git(repo4, "commit", "-q", "-m", "g")
        head4 = resolve(repo4, "HEAD")
        write(os.path.join(live4, "g.py"), b"old\n")
        asked4 = []
        globals()["ci_runs"] = lambda sha: asked4.append(sha) or {"check_runs": [run_("test", conclusion="failure"), run_("relaunch")]}
        err4, out4 = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stderr(err4), contextlib.redirect_stdout(out4):
                rc4 = cmd_pull(repo4, live4, "HEAD", st4)
        finally:
            globals()["ci_runs"] = lambda sha: ci_ok
        with open(os.path.join(live4, "g.py"), "rb") as fh:
            g4 = fh.read()
        check("a --pull of a commit whose CI failed installs nothing, exits 1, and its last line says so with the sha it resolved",
              rc4 == 1 and g4 == b"old\n" and asked4 == [head4] and err4.getvalue().strip().splitlines()[-1] == "rotator-sync: CI failed on %s (test: failure); nothing was installed" % head4[:7]
              and not [n_ for n_ in os.listdir(live4) if ".bak-sync-" in n_ or n_.endswith(".tmp-sync")] and not os.path.exists(journal_path(live4)))
        st4_ = load_json(st4)
        check("... and it records what is waiting (the resolved commit and the differing file) in the drift state", st4_.get("ref") == "HEAD %s" % head4[:7] and st4_.get("differing") == ["g.py"])
        asked4.clear()
        globals()["ci_runs"] = lambda sha: asked4.append(sha) or {"check_runs": [run_("test"), run_("relaunch", "in_progress")]}
        err4 = io.StringIO()
        try:
            with contextlib.redirect_stderr(err4), contextlib.redirect_stdout(io.StringIO()):
                rc4 = cmd_pull(repo4, live4, "HEAD", st4)
        finally:
            globals()["ci_runs"] = lambda sha: ci_ok
        check("... and one whose CI is still running waits, also installing nothing", rc4 == 1 and "waiting for CI on %s" % head4[:7] in err4.getvalue() and open(os.path.join(live4, "g.py"), "rb").read() == b"old\n")
        with contextlib.redirect_stdout(io.StringIO()):
            rc4 = cmd_pull(repo4, live4, "HEAD", st4)
        check("... once CI passed the same commit is installed", rc4 == 0 and open(os.path.join(live4, "g.py"), "rb").read() == b"new\n")
        asked4.clear()
        globals()["ci_runs"] = lambda sha: asked4.append(sha) or {}
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                rc4 = cmd_pull(repo4, live4, "HEAD", st4)
        finally:
            globals()["ci_runs"] = lambda sha: ci_ok
        check("a --pull with nothing to install does not ask GitHub about CI", rc4 == 0 and asked4 == [])
        # Idle priority. No test process is ever raised above Idle (this selftest runs at Idle, as main() lowered it, and so does every child it starts), so nothing is started at Normal
        # here: lower_priority is checked by what it asks Windows for (the calls mocked), and by a real call leaving this process at Idle; the profile's rotator-sync function is run
        # from an Idle shell (a copy of the function runs a stand-in script that prints its own class) and must start the script at Idle and leave the shell's class as it found it
        if os.name == "nt":
            import ctypes
            kd = mock.MagicMock()
            with mock.patch.object(ctypes, "WinDLL", return_value=kd) as wd:
                lower_priority()
            check("rotator-sync asks Windows for IDLE_PRIORITY_CLASS (0x40) for the current process",
                  wd.call_args_list == [mock.call("kernel32")] and kd.SetPriorityClass.call_args_list == [mock.call(kd.GetCurrentProcess.return_value, 0x40)])
            k32 = ctypes.WinDLL("kernel32")
            k32.GetCurrentProcess.restype, k32.GetPriorityClass.argtypes = ctypes.c_void_p, (ctypes.c_void_p,)
            lower_priority()
            check("a real lower_priority call leaves this process at Idle", k32.GetPriorityClass(k32.GetCurrentProcess()) == 0x40)
            probe = "import ctypes as c; k = c.WinDLL('kernel32'); k.GetCurrentProcess.restype = c.c_void_p; k.GetPriorityClass.argtypes = (c.c_void_p,); print(k.GetPriorityClass(k.GetCurrentProcess()))"
            fdir = os.path.join(root, "fn")
            os.makedirs(fdir)
            shutil.copy2(os.path.join(HERE, "rotator-functions.ps1"), fdir)
            write(os.path.join(fdir, "rotator-sync.py"), ("import sys\n" + probe.replace("; ", "\n") + "\nprint('|'.join(sys.argv[1:]))\n").encode())
            ps = (". '%s'; 'shell-before:' + (Get-Process -Id $PID).PriorityClass; rotator-sync --check 'a b'; "
                  "'shell:' + (Get-Process -Id $PID).PriorityClass" % os.path.join(fdir, "rotator-functions.ps1"))
            r = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True, timeout=120)
            out = r.stdout.decode("utf-8", "replace").split()
            check("the rotator-sync function starts it at Idle and keeps its arguments, and its Idle shell stays at Idle", out[:2] == ["shell-before:Idle", "64"]
                  and "--check|a b" in r.stdout.decode("utf-8", "replace") and out[-1:] == ["shell:Idle"])
    finally:
        globals()["task_dir"] = real_task_dir
        globals()["ci_runs"] = real_ci_runs
        rmtree(root)
    print("rotator-sync selftest: all passed")
    return 0


def lower_priority():
    """This process at Idle CPU priority on Windows, before any work: git and every other child inherit it."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32")
        k.GetCurrentProcess.restype = wintypes.HANDLE
        k.SetPriorityClass.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        k.SetPriorityClass(k.GetCurrentProcess(), 0x40)


def inside_repo(live, repo):
    """True when the live folder is the clone's own windows/ folder or anywhere else inside the clone (real paths, case-insensitively on Windows)."""
    def real(p):
        return os.path.normcase(os.path.realpath(p))
    try:
        return os.path.commonpath([real(live), real(repo)]) == real(repo)
    except ValueError:                                  # different drives
        return False


IN_REPO = "rotator-sync: %s is inside the clone %s, so there is nothing to sync: update it with `git pull` in the clone"


def trusted_origin(url):
    return bool(re.fullmatch(r"(?:https://github[.]com/|git@github[.]com:|ssh://git@github[.]com/)EliePoltorak/agent-dashboard(?:[.]git)?/?", url, re.I))


def main(argv=None):
    lower_priority()
    for stream in (sys.stdout, sys.stderr):      # #58: a live path the console code page cannot encode must not turn a finished pull into a crash
        with contextlib.suppress(AttributeError, ValueError):
            stream.reconfigure(errors="backslashreplace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--check", action="store_true")
    g.add_argument("--pull", action="store_true")
    g.add_argument("--selftest", action="store_true")
    ap.add_argument("--quiet", action="store_true", help="with --check: print nothing")
    fg = ap.add_mutually_exclusive_group()
    fg.add_argument("--fetch", action="store_true", help="with --check: fetch even when the last fetch was less than %d hours ago" % (FETCH_EVERY // 3600))
    fg.add_argument("--no-fetch", action="store_true", help="with --check: never fetch, compare with the clone as it is")
    ap.add_argument("--repo", help="local clone of the repo (default: repoClone in rotator.local.json)")
    ap.add_argument("--live", help="the rotator folder (default: liveDir in rotator.local.json, else this script's folder)")
    ap.add_argument("--ref", default="origin/main")
    ap.add_argument("--state", default=DEFAULT_STATE, help="drift state file")
    a = ap.parse_args(argv)
    if a.selftest:
        assert trusted_origin("git@github.com:EliePoltorak/agent-dashboard.git")
        assert trusted_origin("https://github.com/EliePoltorak/agent-dashboard")
        assert not trusted_origin("https://github.com/EliePoltorak/agent-dashboard-fork")
        assert not trusted_origin("https://github.com@example.com/EliePoltorak/agent-dashboard")
        return selftest()
    cfg = load_json(os.path.join(HERE, "rotator.local.json"))
    repo = a.repo or cfg.get("repoClone")
    if not repo:
        raise SystemExit("rotator-sync: no clone: set repoClone in rotator.local.json or pass --repo")
    live = os.path.abspath(os.path.expanduser(a.live or cfg.get("liveDir") or HERE))   # the journal stores these paths: a relative one would be
    # resolved against whatever folder the next --check runs in, which could judge an interrupted update finished and skip its rollback
    if inside_repo(live, repo):
        # Running from the clone itself: the files ARE the clone's working tree, so comparing them with the ref would only report whatever
        # the checkout is behind or ahead by as an "update available", and --pull would overwrite the working tree. `git pull` is the update here.
        if a.check:
            update_state(a.state, lambda st: st.update({"checked": int(time.time()), "ref": "%s (in the clone)" % a.ref, "differing": [], "missingLive": []}))
        if not a.quiet or a.pull:
            (sys.stdout if a.check else sys.stderr).write((IN_REPO % (live, repo)) + "\n")
        return 0 if a.check else 1
    origin = git(repo, "remote", "get-url", "origin", check=False)
    if origin.returncode or not trusted_origin(origin.stdout.decode("utf-8", "replace").strip()):
        print("rotator-sync: expected origin to be github.com/EliePoltorak/agent-dashboard", file=sys.stderr)
        return 3  # 1 is drift, 2 triggers the older CLI fallback
    if a.check:
        return cmd_check(repo, live, a.ref, a.state, a.quiet, a.fetch, a.no_fetch)
    return cmd_pull(repo, live, a.ref, a.state)


if __name__ == "__main__":
    sys.exit(main())
