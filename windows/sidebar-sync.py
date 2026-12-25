"""sidebar-sync.py: carry the Claude desktop app's sidebar PINS across app seats at seat-switch time (agent-dashboard issue #10, PR 1).

Called by claude-app-rotator.ps1 (which holds the seat lock with the app closed and owns every durable step):

  --stage   --leaving <seat> --target <seat> --gen <gen>   read the seats, work out the pins the target should have, and build the
                                                          staging copy under <seats>\\.sidebar-sync-work\\<gen>\\ (READ-ONLY elsewhere)
  --verify  --gen <gen> --target <seat>                   after the app starts: compare the three pin stores with the installed pins; report, and take a pin the app
                                                          dropped at launch out of the seat's baseline (`pins`, `dropped`) so it is not later read as an unpin
                                                          (its copies of the live databases are taken under the seat lock, a busy lock retried for up to 90 s; the dropped set is also recorded in <gen>\\dropped-pending.json BEFORE the seat lock is waited for: honoured at the seat's next
                                                          departure for the same baseline gen + creation times, and carried across a stash-install continuation; removed with its gen dir)
  --dry-run --target <seat>                               print what a switch to <seat> would change; changes no pin state, baseline or profile (only temp snapshots and, at most, an empty .sync-history.lock), works with the app open; its live snapshot (only when a leaving seat needs one) is taken under .seat-write.lock (a transient delete-on-close file, up to 5 s; busy: prints "try again" and exits 1; a history sync still running after 5 s: "dry run skipped", exit 0)
  --confirm-unpin-all <seat> --gen <gen>                  once, after a switch: accept just the held unpins from that exact departure (state only)
  --forget  <seat>                                        drop a seat's baseline and its departure marker (README reset steps)
  --reset                                                 drop EVERY seat's baseline and marker, then the state file (last), under the seat lock

The pin list lives in THREE places the app reads: IndexedDB `store:pin-state:dframe-starred-code` (`starredIds`), Local Storage
`LSS-persisted.starred-local-code-sessions` and claude_desktop_config.json `preferences.epitaxyPrefs.starred-local-code-sessions`. Session
ids differ per seat, so pins are mapped through `cliSessionId`. The design is in the plan (wiki handoffs, sidebar-sync-issue10-plan).

Python's own writes: the global state file (one atomic replace, either after the decision and BEFORE any staged copy is built, or on explicit unpin confirmation), <gen>\\, and the one narrowing
of a seat's baseline by --verify (under the seat lock, temp + replace, never creating the file); --forget and --reset delete files. Every profile, marker and config
write is the rotator's. Stdlib only. Run as `py -3 -I sidebar-sync.py ...`.

Departure evidence: each seat has ONE marker `sidebar-departure.json`, replaced at every departure (never appended), in one of three forms: FULL {dep, at, baseline, created}
(merged once, or reported when it cannot be read; baseline null = a first departure); STARTED {dep} (the departure began and was never completed: reported as not synced);
DISMISSED {dep, dismissed: true} (dropped on purpose by the rotator, nothing to sync or already reported: silent). The
state file records, per seat, the last departure merged or dismissed {dep, base, observed}; a marker is merged once (its `dep` is then in the state), against
`observed` when its baseline is the lineage already merged, else against the baseline's own pins.
"""
import argparse
import base64
import copy
import errno
import fnmatch
import glob
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # -I drops the script directory from sys.path
import sidebar_ldb as L  # noqa: E402

STATE = '.sidebar-sync-state.json'
WORK = '.sidebar-sync-work'
DECISION = 'decision.json'          # <gen>\decision.json: the not_synced / dismissed seats, written just BEFORE the state commit (before the databases are staged)
SYNC_LOCK = '.sidebar-sync.lock'
HIST_LOCK = '.sync-history.lock'
BASELINE, DEPARTURE = 'sidebar-baseline.json', 'sidebar-departure.json'
LS_DIR = ('Local Storage', 'leveldb')
IDB_DIR = ('IndexedDB', 'https_claude.ai_0.indexeddb.leveldb')
LS_PIN_NAME = 'LSS-persisted.starred-local-code-sessions'
CFG_PIN = 'starred-local-code-sessions'
STATE_VERSION = 2


class Skip(Exception):
    """Not an error: staging is skipped for this reason (reported, the switch goes on)."""


def now_ms():
    return int(time.time() * 1000)


def now_filetime():
    """The rotator's departure-marker clock ([DateTime]::UtcNow.ToFileTimeUtc(): 100 ns ticks since 1601), so a dry-run marker sorts among real ones."""
    return int((time.time() + 11644473600) * 10 ** 7)


def sha256_file(p):
    return hashlib.sha256(open(p, 'rb').read()).hexdigest()


def jread(p):
    with open(p, 'rb') as f:
        return json.loads(f.read().decode('utf-8-sig'))


def jdump(o):
    return json.dumps(o, separators=(',', ':'), ensure_ascii=False)


def write_text(p, s):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, 'w', encoding='utf-8', newline='\n') as f:
        f.write(s)


# ---- seats, records -----------------------------------------------------------------------------------------------------------

def read_owner_text(path):
    """The text of an owner-uuid.txt, stripped, decoded the way PowerShell's Get-Content (which the rotator writes and reads it with) does: a UTF-32 or UTF-16 byte-order mark
    selects that encoding, a UTF-8 BOM is dropped, no BOM means UTF-8. Raises OSError or a UnicodeDecodeError (a ValueError) when it cannot be read."""
    with open(path, 'rb') as fh:
        raw = fh.read()
    if raw.startswith((b'\xff\xfe\x00\x00', b'\x00\x00\xfe\xff')):
        enc = 'utf-32'
    elif raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        enc = 'utf-16'
    else:
        enc = 'utf-8-sig'
    return raw.decode(enc).strip()


def list_seats(seats_root):
    """{seat: account uuid}: non-dot directories with owner-uuid.txt."""
    out = {}
    try:
        names = sorted(os.listdir(seats_root))
    except OSError:
        return out
    for n in names:
        d = os.path.join(seats_root, n)
        f = os.path.join(d, 'owner-uuid.txt')
        if not n.startswith('.') and os.path.isdir(d) and os.path.isfile(f):
            try:
                u = read_owner_text(f)
            except (OSError, ValueError, UnicodeDecodeError):
                continue                                    # one seat's unreadable owner file (UnicodeDecodeError is a ValueError) must not stop the whole stage
            if u:
                out[n] = u
    return out


def owner_file_state(seats_root, name):
    """Why a seat folder is not in list_seats(): 'empty' (owner-uuid.txt exists and holds nothing but whitespace), 'unreadable' (it exists and cannot be read as text), else 'missing'."""
    f = os.path.join(seats_root, name, 'owner-uuid.txt')
    if not os.path.isfile(f):
        return 'missing'
    try:
        return 'ok' if read_owner_text(f) else 'empty'
    except (OSError, ValueError):
        return 'unreadable'


class Rec:
    __slots__ = ('sid', 'cli', 'archived', 'last', 'title')

    def __init__(self, sid, cli, archived, last, title):
        self.sid, self.cli, self.archived, self.last, self.title = sid, cli, archived, last, title


class View:
    """One seat's records: sid -> Rec, cli -> copies (preferred first: unarchived, then newest lastActivityAt)."""

    def __init__(self, recs):
        self.recs = recs
        self.by_cli = {}
        for r in recs.values():
            self.by_cli.setdefault(r.cli, []).append(r)
        for v in self.by_cli.values():
            v.sort(key=lambda r: (r.archived, -r.last, r.sid))

    def sids(self, cli):
        return {r.sid for r in self.by_cli.get(cli, [])}


def read_view(app_dir, acct):
    """Every org folder of the account: <app>\\claude-code-sessions\\<acct>\\<org>\\local_*.json. Unreadable records are skipped."""
    recs = {}
    for p in glob.glob(os.path.join(app_dir, 'claude-code-sessions', acct, '*', 'local_*.json')):
        try:
            j = jread(p)
            cli = j.get('cliSessionId')
            sid = j.get('sessionId') or os.path.splitext(os.path.basename(p))[0]
            if not isinstance(cli, str) or not cli or not isinstance(sid, str):
                continue
            last = j.get('lastActivityAt')
            recs[sid] = Rec(sid, cli, bool(j.get('isArchived')), last if isinstance(last, (int, float)) else 0, str(j.get('title') or sid))
        except (OSError, ValueError, AttributeError):
            continue
    return View(recs)


# ---- the pin stores -----------------------------------------------------------------------------------------------------------

class Pins:
    def __init__(self, ok, why='', pins=None, manifest=None):
        self.ok, self.why, self.pins, self.manifest = ok, why, pins or [], manifest or {}
        self.ls_json = self.idb_obj = self.idb_key = self.idb_raw = None      # what a fresh read saw, so staging need not read the same databases again


def _str_list(x):
    return isinstance(x, list) and all(isinstance(s, str) for s in x)


UNCLEAN_WHY = "the pin store's log is damaged mid-file; the app rewrites it in time"


def read_ls_pins(ls_dir, guard=None):
    snap = L.read_snapshot(ls_dir, guard)
    e = snap.entries.get(L.ls_key(LS_PIN_NAME))
    if not e:
        raise L.LdbError('Local Storage has no pin list')
    j = json.loads(L.ls_decode(e[1]))
    if not isinstance(j, dict) or not _str_list(j.get('value')):
        raise L.LdbError('Local Storage pin list has an unknown shape')
    return j, snap


def read_idb_pins(idb_dir, guard=None):
    snap = L.read_snapshot(idb_dir, guard)
    db = {k: v for k, (s, v) in snap.entries.items()}
    k = L.idb_pin_key(db)
    if k is None:
        raise L.LdbError('IndexedDB has no (single) pin state')
    txt = L.idb_json(db[k])
    if txt is None:
        raise L.LdbError('IndexedDB pin state is not a one-byte V8 string')
    j = json.loads(txt)
    ids = j.get('state', {}).get('starredIds') if isinstance(j, dict) and isinstance(j.get('state'), dict) else None
    if not _str_list(ids):
        raise L.LdbError('IndexedDB pin state has an unknown shape')
    return j, k, db[k], snap


def read_pins(ls_dir, idb_dir, guards=(None, None)):
    """The seat's pin list from its two databases; ok only when both are readable and agree (as sets)."""
    try:
        ls, lsnap = read_ls_pins(ls_dir, guards[0])
        idb, ik, iraw, isnap = read_idb_pins(idb_dir, guards[1])
    except (L.LdbError, OSError, ValueError) as e:
        return Pins(False, 'pin stores unreadable (%s)' % e)
    # a snapshot with damage MID-FILE (a CRC-valid record in a later block) stopped at the first damaged log record: what it holds is what PRECEDES the damage, and leveldb itself goes on
    # reading after it, so a later write may be missing here (a stale value). It is never used for a decision; the damage heals when the app rewrites the log. A torn TAIL alone (nothing valid
    # after it) is not refused: the records equal what leveldb sees
    for what, sn in (('Local Storage', lsnap), ('IndexedDB', isnap)):
        if sn.damaged_mid:
            return Pins(False, 'pin stores unreadable (%s: %s)' % (what, UNCLEAN_WHY))
    if set(ls['value']) != set(idb['state']['starredIds']):
        return Pins(False, 'Local Storage and IndexedDB disagree about the pins')
    p = Pins(True, '', list(ls['value']), {'ls': lsnap.manifest.number, 'idb': isnap.manifest.number})
    p.ls_json, p.idb_obj, p.idb_key, p.idb_raw = ls, idb, ik, iraw
    return p


def seat_dirs(seat_dir):
    return os.path.join(seat_dir, *LS_DIR), os.path.join(seat_dir, *IDB_DIR)


# ---- state, markers ---------------------------------------------------------------------------------------------------------

def empty_state():
    return {'version': STATE_VERSION, 'gen': '', 'pins': {}, 'seats': {}}


def load_state(path):
    """The empty state when the file is absent; the dict when readable; Skip when present but unreadable or of another version (no staging)."""
    if not os.path.exists(path):
        return empty_state()
    try:
        j = jread(path)
        if not isinstance(j, dict) or j.get('version') != STATE_VERSION or not isinstance(j.get('pins'), dict) or not isinstance(j.get('seats'), dict) \
                or not all(isinstance(v, bool) for v in j['pins'].values()) or not all(isinstance(v, dict) for v in j['seats'].values()):
            raise ValueError('unknown shape')
        return j
    except (OSError, ValueError) as e:
        raise Skip('the sidebar state file is unreadable (%s)' % e)


def write_state(path, state):
    """The commit: the whole state in one atomic replace (temp sibling, then os.replace). Skip when it cannot be written (nothing is staged then)."""
    tmp = path + '.tmp'
    try:
        write_text(tmp, jdump(state))
        os.replace(tmp, path)
    except OSError as e:
        raise Skip('the sidebar state could not be written (%s)' % e)


def load_marker(path):
    """A seat's departure marker as a dict with a `dep`; an unreadable or ill-shaped one becomes {dep: 'unreadable:<sha>', bad: True}."""
    try:
        j = jread(path)
        if isinstance(j, dict) and isinstance(j.get('dep'), str) and j['dep']:
            return j
    except (OSError, ValueError):
        pass
    try:
        sha = sha256_file(path)
    except OSError:
        sha = '?'
    return {'dep': 'unreadable:' + sha, 'bad': True}


def departure_changes(view, base_pins, cur_pins, state_pins):
    """{cli: bool} a departure observed, per cli ONCE across all its copies (S77). Only mapped copies count, so a vanished record is never a
    removal and a replacement copy (not in the baseline) is never one. Pinned now where it was not in the baseline: pin. A copy pinned in the
    baseline and now unpinned, with no copy pinned: unpin. A cli unchanged since the baseline is no evidence (it must not undo another seat's
    change); it is recorded only when the state has no entry for it yet."""
    out = {}
    for cli in view.by_cli:
        sids = view.sids(cli)
        now, was = bool(sids & cur_pins), bool(sids & base_pins)
        if now and (not was or cli not in state_pins):
            out[cli] = True
        elif was and not now:
            out[cli] = False
    return out


def held_unpin(seats, seat, target, marker, stash, effective, view):
    """Bind the confirmation to the exact departure, account pair and SID -> CLI mapping. A continuation can have a
    different effective baseline than the file, so retain that set too. The digest detects changes, not malicious edits."""
    ids = sorted(effective)
    mapping = [(sid, view.recs[sid].cli) for sid in ids if sid in view.recs]
    facts = [seat, seats[seat], target, seats[target], marker, stash.manifest, ids, mapping]
    return {'target': target, 'ids': ids, 'digest': hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()}


def check_marker(m, pins):
    """None when the marker can be read against the seat's stash, else why the departure cannot be merged. The baseline is only as good as its `created`: it
    must equal the creation times of the live databases at the departure (so it belongs to THIS activation's install)."""
    if m.get('bad'):
        return 'its departure record is unreadable'
    if 'baseline' not in m:
        # a STARTED {dep} marker: the rotator wrote it when the departure began and never completed it (a crash, a failed mirror or a failed full-marker write). A marker the
        # rotator dismissed ON PURPOSE carries `dismissed: true` and is handled before this (compute)
        return 'its departure was started but not completed'
    base = m.get('baseline')
    if not isinstance(base, dict) or not _str_list(base.get('pins')) or not isinstance(base.get('manifest'), dict) or not isinstance(base.get('gen'), str):
        return 'it has no baseline'
    inst, created = base.get('created'), m.get('created')
    if not isinstance(inst, dict) or not isinstance(inst.get('ls'), int) or not isinstance(inst.get('idb'), int) or not isinstance(created, dict):
        return 'no record of what was installed'
    if created != inst:
        return 'its sidebar databases were recreated since the last switch in'
    for k in ('ls', 'idb'):
        if not isinstance(base['manifest'].get(k), int) or pins.manifest[k] < base['manifest'][k]:
            return 'its sidebar databases were recreated since the last switch in'
    return None


# ---- the plan ---------------------------------------------------------------------------------------------------------------

class Plan:
    def __init__(self):
        self.state = None            # the new global state (dict): committed by run_stage right after the decision
        self.new_list = None         # the target's new pin list, or None when the target is unreadable
        self.old_list = None
        self.adds, self.removes = [], []     # (sid, title)
        self.no_copy = 0
        self.no_copy_items = []      # [(cli, title)] pinned elsewhere, no record on the target
        self.unknown = 0
        self.not_synced = []         # lines
        self.not_synced_seats = []   # seats whose departure was not read
        self.dismissed_seats = []    # seats whose FIRST departure was dismissed for want of a baseline (not an error, but their edits were not applied either)
        self.skips = []              # reasons staging did not happen
        self.lines = []              # report lines
        self.target_pins = None      # Pins of the target's stash


def compute(seats, views, state, markers, stash_pins, target, gen):
    """The whole decision, from already-read inputs.
    seats {seat: acct}; views {seat: View}; state dict (empty_state() when there is none); markers {seat: marker dict}; stash_pins {seat: Pins}; -> Plan.
    Every marker whose `dep` differs from the state's record of that seat is merged (or dismissed) ONCE, oldest `at` first, and recorded in plan.state.seats."""
    plan = Plan()
    tview = views[target]
    pins = dict(state['pins'])
    merged = {k: dict(v) for k, v in state['seats'].items()}
    pending = sorted(((m.get('at') if isinstance(m.get('at'), (int, float)) else 0, s, m) for s, m in markers.items() if merged.get(s, {}).get('dep') != m['dep']),
                     key=lambda t: (t[0], t[1]))
    for at, s, m in pending:
        sp = stash_pins.get(s)
        if m.get('dismissed') is True and not m.get('bad'):
            # DISMISSED {dep, dismissed: true}, on purpose by the rotator (nothing to sync: no baseline and no live databases at the departure, or the repair path already reported the loss): silent
            merged[s] = {'dep': m['dep']}
            plan.lines.append('departure of %s: dismissed on purpose, nothing to merge' % s)
            continue
        why = (sp.why if sp else 'its stash was not read') if (sp is None or not sp.ok) else check_marker(m, sp)
        if why:
            merged[s] = {'dep': m['dep']}                   # dismissed: it can never become valid, so it is not looked at again
            if why == 'it has no baseline' and s not in state['seats']:
                plan.dismissed_seats.append(s)
                plan.lines.append('first departure of %s: it has no baseline yet (it was never entered through this sync), so there is nothing to compare' % s)
            else:
                plan.not_synced_seats.append(s)
                plan.not_synced.append('edits made on %s were not synced: %s; redo them' % (s, why))
            continue
        base = m['baseline']
        prev = merged.get(s, {})
        base_pins = set(prev['observed']) if prev.get('base') == base['gen'] and isinstance(prev.get('observed'), list) else set(base['pins'])
        # pins the app dropped at launch (written by the verifier) are no evidence of an unpin, on either path, but only for the activation that produced them
        # (dropped_created = its live creation times): a later activation of the same lineage (a continuation) has other creation times, so a pin the user
        # re-pinned and later really unpins is not swallowed. A baseline without dropped_created (old format) counts as matching.
        if _str_list(base.get('dropped')) and ('dropped_created' not in base or base['dropped_created'] == m.get('created')):
            base_pins -= set(base['dropped'])
        base_pins -= set(m.get('_pending_dropped') or [])         # drops a verify recorded in <gen>\dropped-pending.json, before it waited for the seat lock (see save_pending_dropped)
        ch = departure_changes(views[s], base_pins, set(sp.pins), pins)
        merged[s] = {'dep': m['dep'], 'base': base['gen'], 'observed': list(sp.pins)}
        # A simultaneous empty read in BOTH stores can be an in-place reset. Do not turn it into a mass deletion (#93).
        # Keep ordinary last-pin and partial edits working. Acknowledge the observation once, even if the install fails.
        if not sp.pins and len(base_pins) > 1 and ch:
            for cli in ch:
                pins.setdefault(cli, True)  # preserve an unknown baseline pin; never undo another seat's explicit unpin
            plan.not_synced_seats.append(s)
            why = 'all %d baseline pins disappeared on %s; %d mapped unpins held' % (len(base_pins), s, len(ch))
            # Only the newest marker, written by THIS switch, can be confirmed. Replaying an older one could override
            # a later seat's changes. The CLI also requires an actual successful install for this generation.
            if m['dep'] == gen and s != target and s == pending[-1][1]:
                merged[s]['held_unpin'] = held_unpin(seats, s, target, m, sp, base_pins, views[s])
                why += ("; if intentional, after a successful switch and before the next one, use --confirm-unpin-all '%s' --gen %s"
                        % (s.replace("'", "''"), gen))
            else:
                why += '; check pins after switching; a past departure cannot be confirmed'
            plan.not_synced.append(why)
        else:
            pins.update(ch)
    for seen in merged.values():
        if seen.get('dep') != gen:
            seen.pop('held_unpin', None)      # one decision window; an old hold cannot authorize a later stage
    tp = stash_pins.get(target)
    plan.target_pins = tp
    if tp is None or not tp.ok:
        plan.skips.append('the target seat %s: %s' % (target, tp.why if tp else 'no stash'))
        plan.state = {'version': STATE_VERSION, 'gen': gen, 'pins': pins, 'seats': merged}
        return plan
    cur = list(tp.pins)
    new = list(cur)
    curset = set(cur)
    for cli, copies in sorted(tview.by_cli.items()):
        if cli in pins:
            want = pins[cli]
            sids = {r.sid for r in copies}
            if want and not (sids & curset):
                new.append(copies[0].sid)
                plan.adds.append((copies[0].sid, copies[0].title))
            elif not want:
                for r in copies:
                    if r.sid in curset:
                        new = [x for x in new if x != r.sid]
                        plan.removes.append((r.sid, r.title))
        else:
            if {r.sid for r in copies} & curset:                     # unknown: the target keeps its own value; a pin is recorded as observed intent (S65)
                pins[cli] = True
                plan.unknown += 1
    titles = {cli: copies[0].title for v in views.values() for cli, copies in v.by_cli.items()}
    plan.no_copy_items = sorted((cli, titles.get(cli, cli)) for cli, want in pins.items() if want and cli not in tview.by_cli)
    plan.no_copy = len(plan.no_copy_items)
    plan.old_list, plan.new_list = cur, new
    plan.state = {'version': STATE_VERSION, 'gen': gen, 'pins': pins, 'seats': merged}
    return plan


# ---- locks -------------------------------------------------------------------------------------------------------------------

class Lock:
    """Context manager: a file created with O_CREAT|O_EXCL (O_TEMPORARY where it exists: deleted when the handle closes, even on a kill)."""

    def __init__(self, path, wait=20, why='another sidebar sync is running'):
        self.path, self.wait, self.fd, self.why = path, wait, None, why

    def __enter__(self):
        end = time.time() + self.wait
        while True:
            try:
                self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_TEMPORARY', 0))
                return self
            except OSError as e:
                # the lock is held: FileExistsError, and on Windows the sharing errors a just-closed or just-deleted lock file gives (PermissionError / EACCES, EBUSY,
                # winerror 32 sharing violation, 33 lock violation) are retried until the wait ends; any other OSError cannot get better and skips at once
                if isinstance(e, FileExistsError) or isinstance(e, PermissionError) or e.errno in (errno.EACCES, errno.EBUSY) or getattr(e, 'winerror', None) in (32, 33):
                    if time.time() >= end:
                        raise Skip(self.why)
                    time.sleep(0.5)
                else:
                    raise Skip('cannot take the sidebar sync lock (%s)' % e)

    def __exit__(self, *a):
        os.close(self.fd)
        if not hasattr(os, 'O_TEMPORARY'):
            try:
                os.unlink(self.path)
            except OSError:
                pass


class HistLock:
    """.sync-history.lock opened like sync-app-history.ps1 does ([IO.File]::Open ... FileShare.None) so no history sync writes records while
    they are read. Windows only; elsewhere a no-op."""

    def __init__(self, path, wait=20):
        self.path, self.wait, self.h = path, wait, None

    def __enter__(self):
        if os.name != 'nt':
            return self
        import ctypes
        k = ctypes.windll.kernel32
        k.CreateFileW.restype = ctypes.c_void_p
        end = time.time() + self.wait
        while True:
            h = k.CreateFileW(self.path, 0xC0000000, 0, None, 4, 0, None)      # GENERIC_READ|WRITE, no sharing, OPEN_ALWAYS
            if h not in (None, ctypes.c_void_p(-1).value):
                self.h = h
                return self
            if time.time() >= end:
                raise Skip('a history sync is running (its records are not read while it writes)')
            time.sleep(1)

    def __exit__(self, *a):
        if self.h:
            import ctypes
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(self.h))


# ---- inputs from disk ---------------------------------------------------------------------------------------------------------

def load_pending_dropped(seats_root):
    '''[{target, baseline_gen, created, dropped}]: the drops a verify recorded (whenever it found any, before it waited for the seat lock), from every generation directory.'''
    out = []
    wd = os.path.join(seats_root, WORK)
    try:
        names = sorted(os.listdir(wd))
    except OSError:
        return out
    for n in names:
        try:
            j = jread(os.path.join(wd, n, PENDING_DROPPED))
        except (OSError, ValueError):
            continue
        if isinstance(j, dict) and _str_list(j.get('dropped')) and isinstance(j.get('baseline_gen'), str):
            out.append(j)
    return out


def pending_dropped_for(pending, seat, m):
    '''The ids a verify recorded for this seat's marker: the same target, the same baseline lineage (gen) and the same activation (the marker's `created`): pins the app dropped
    at launch, not unpinned by the user. [] when the marker has no readable baseline.'''
    base = m.get('baseline')
    if not isinstance(base, dict) or not isinstance(base.get('gen'), str):
        return []
    return sorted({x for p in pending if p.get('target') == seat and p['baseline_gen'] == base['gen'] and p.get('created') == m.get('created') for x in p['dropped']})


def load_markers(seats_root, seats):
    out = {}
    pending = None
    for s in seats:
        cp = os.path.join(seats_root, s, DEPARTURE)
        if os.path.exists(cp):
            m = load_marker(cp)
            if pending is None:
                pending = load_pending_dropped(seats_root)
            m['_pending_dropped'] = pending_dropped_for(pending, s, m)
            out[s] = m
    return out


def gather(seats_root, app_dir, seats, target, state, markers, leaving='', known=None, extra=None):
    """views and stash pins, read only for the seats the decision needs: the target, every seat with a marker not yet merged, and (records only, for the report's
    titles) the leaving seat. `extra` = {seat: (ls_dir, idb_dir)} replaces a seat's stash dirs (dry run's live snapshot). `known` = {seat: Pins} already read by
    this stage (the target's, read first): not read again."""
    merged = state['seats']
    pending = {s for s, m in markers.items() if merged.get(s, {}).get('dep') != m['dep']}
    views, stash = {}, {}
    for s, acct in seats.items():
        need = s == target or s in pending or s in (extra or {})
        if need or s == leaving:
            views[s] = read_view(app_dir, acct)
        if need:
            stash[s] = (known or {}).get(s) or read_pins(*((extra or {}).get(s) or seat_dirs(os.path.join(seats_root, s))))
    return views, stash


def new_config_bytes(app_dir, pins):
    """-> None when the config's list already holds these pins, else (sha256 of the config read, new file bytes). Skip when the file's
    shape cannot be verified (it must round-trip byte for byte through json with indent 2)."""
    p = os.path.join(app_dir, 'claude_desktop_config.json')
    try:
        raw = open(p, 'rb').read()
        cfg = json.loads(raw.decode('utf-8'))
        if json.dumps(cfg, indent=2, ensure_ascii=False).encode('utf-8') != raw:
            raise ValueError('formatting not reproducible')
        prefs = cfg['preferences']['epitaxyPrefs']
        cur = prefs[CFG_PIN]
        if not _str_list(cur):
            raise ValueError('pin list has an unknown shape')
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise Skip('config not changed (%s)' % e)
    if set(cur) == set(pins):
        return None
    prefs[CFG_PIN] = list(pins)
    return hashlib.sha256(raw).hexdigest(), json.dumps(cfg, indent=2, ensure_ascii=False).encode('utf-8')


def _title_lines(prefix, items):
    return ['  %s %s (%s)' % (prefix, t, s) for s, t in items]


def report_text(plan, target, leaving, dry=False):
    out = ['sidebar pins: %s -> %s%s' % (leaving or '?', target, ' (dry run)' if dry else '')]
    if plan.new_list is not None:
        out.append('pin changes for %s: %d add, %d remove' % (target, len(plan.adds), len(plan.removes)))
        out += _title_lines('pin', plan.adds) + _title_lines('unpin', plan.removes)
        out.append('no copy on %s (pinned once this seat has a copy): %d' % (target, plan.no_copy))
        out += ['  no copy: %s (%s)' % (t, c) for c, t in plan.no_copy_items]
        out.append('pinned on %s, unknown elsewhere (kept, recorded): %d' % (target, plan.unknown))
    for s in plan.skips:
        out.append('skipped: ' + s)
    for s in plan.not_synced:
        out.append('not synced: ' + s)
    out += plan.lines
    return '\n'.join(out) + '\n'


# ---- stage -------------------------------------------------------------------------------------------------------------------

def stage_databases(seats_root, target, gdir, new_list, old_list, tp=None, guards=(None, None)):
    """Copy the target's two sidebar dirs into the gen dir and write the new pin list into the COPIES. Returns the manifest numbers; on any
    failure removes what it made and raises Skip."""
    src = os.path.join(seats_root, target)
    made = []
    try:
        for rel in (LS_DIR[0], IDB_DIR[0]):
            dst = os.path.join(gdir, rel)
            made.append(dst)             # registered BEFORE the copy: one that fails part-way leaves a partial dir that the cleanup below must remove too
            shutil.copytree(os.path.join(src, rel), dst)
        ls_dir, idb_dir = (os.path.join(gdir, *LS_DIR), os.path.join(gdir, *IDB_DIR))
        ts = now_ms()
        if tp is not None and tp.ls_json is not None and tp.idb_raw is not None:      # the stash was read once, by this stage, and the copy is byte-identical
            lj, ik, iv = copy.deepcopy(tp.ls_json), tp.idb_key, tp.idb_raw
        else:
            lj, _ = read_ls_pins(ls_dir)
            _, ik, iv, _ = read_idb_pins(idb_dir)
        lj['value'] = list(new_list)
        lj['timestamp'] = ts
        ij = json.loads(L.idb_json(iv))
        ij['state']['starredIds'] = list(new_list)
        ij['updatedAt'] = ts
        new_iv = L.idb_replace(iv, json.dumps(ij, separators=(',', ':'), ensure_ascii=True))      # IndexedDB values are one-byte V8 strings: escape anything non-ASCII (the reader decodes \u escapes)
        L.append_batch(ls_dir, [(L.ls_key(LS_PIN_NAME), L.ls_encode(jdump(lj)))], guards[0])
        L.append_batch(idb_dir, [(ik, new_iv)], guards[1])
        back = read_pins(ls_dir, idb_dir, guards)
        if not back.ok or back.pins != list(new_list):
            raise L.LdbError('the staged stores do not read back as written (%s)' % (back.why or 'differs'))
        return back.manifest
    except (L.LdbError, OSError, ValueError, KeyError, TypeError) as e:
        for d in made:
            shutil.rmtree(d, ignore_errors=True)
        raise Skip('staging refused (%s)' % e)


def baseline_obj(gen, pins, manifest):
    """What was installed: the rotator adds `created` (the creation times of the live databases right after the install) and writes it once."""
    return {'gen': gen, 'pins': list(pins), 'manifest': manifest}


def prepare_config(app_dir, pins, gdir, name, pair):
    """The shared config's outcome for a pin list: 'match', 'prepared' (<gen>\\<name> written, naming `pair`) or 'refused: <why>'. Any older file of that name goes."""
    path = os.path.join(gdir, name)
    try:
        os.unlink(path)
    except OSError:
        pass
    try:
        cfg = new_config_bytes(app_dir, pins)
    except Skip as e:
        return 'refused: %s' % e
    if cfg is None:
        return 'match'
    write_text(path, jdump({'sha256': cfg[0], 'pair': pair, 'b64': base64.b64encode(cfg[1]).decode('ascii')}))
    return 'prepared'


def run_stage(a):
    seats_root, app_dir, gen = a.seats, a.app, a.gen
    gdir = os.path.join(seats_root, WORK, gen)
    os.makedirs(gdir, exist_ok=True)
    if os.path.exists(os.path.join(gdir, 'result.json')):          # a generation is used by one stage only (the rotator allocates it unique)
        sys.stderr.write('sidebar-sync: generation %s already has a result\n' % gen)
        return 1
    res = {'status': 'skipped', 'n': 0, 'reason': ''}
    plan = None
    stash_cfg = ('refused: the target seat was not read', 'stash')
    config_outcome, config_pair = stash_cfg           # the shared config's outcome for the pair that is to be installed
    try:
        seats = list_seats(seats_root)
        if a.target not in seats:
            raise Skip('%s is not a seat with an owner-uuid.txt' % a.target)
        # FIRST, before anything that can Skip, wait or run long: the stash pair's baseline and its config outcome. They need only the target's own pin
        # list (read once here and reused below), no records and no locks, so a stash-pair install gets its baseline whatever happens later, even when
        # this stage is Skipped or killed (the rotator reads stash-result.json for exactly that case).
        ls_key = L.ls_key(LS_PIN_NAME)
        guards = (L.StageGuard(lambda key: key == ls_key), L.StageGuard(L.is_idb_pin_key))
        tp = read_pins(*seat_dirs(os.path.join(seats_root, a.target)), guards=guards)
        bs = os.path.join(gdir, 'baseline-stash.json')
        if tp.ok:
            write_text(bs, jdump(baseline_obj(gen, tp.pins, tp.manifest)))
        else:
            try:
                os.unlink(bs)
            except OSError:
                pass
        stash_cfg = (prepare_config(app_dir, tp.pins, gdir, 'config-stash.json', 'stash') if tp.ok else 'refused: the target seat was not read', 'stash')
        config_outcome, config_pair = stash_cfg
        # marker_ok: the target's own departure marker reads cleanly against the stash that a stash install puts in. Only then may the rotator continue that
        # seat's baseline lineage instead of using baseline-stash.json (a marker whose manifests are newer than the stash's belongs to other databases).
        marker_ok = False
        mp = os.path.join(seats_root, a.target, DEPARTURE)
        if tp.ok and os.path.exists(mp):
            marker_ok = check_marker(load_marker(mp), tp) is None
        write_text(os.path.join(gdir, 'stash-result.json'), jdump({'target': a.target, 'gen': gen, 'config': stash_cfg[0], 'config_pair': 'stash', 'marker_ok': marker_ok}))
        with Lock(os.path.join(seats_root, SYNC_LOCK)), HistLock(os.path.join(seats_root, HIST_LOCK)):
            spath = os.path.join(seats_root, STATE)
            state = load_state(spath)
            markers = load_markers(seats_root, seats)
            views, stash = gather(seats_root, app_dir, seats, a.target, state, markers, leaving=a.leaving, known={a.target: tp})
            plan = compute(seats, views, state, markers, stash, a.target, gen)
            if a.leaving and a.leaving not in seats:
                # the leaving seat is not a seat with a readable owner-uuid.txt, so its departure marker was never loaded: say so instead of ignoring its edits
                why_ = {'empty': 'its owner-uuid.txt is empty', 'unreadable': 'its owner-uuid.txt cannot be read'}.get(owner_file_state(seats_root, a.leaving), 'it has no owner-uuid.txt')
                plan.not_synced_seats.append(a.leaving)
                plan.not_synced.append('edits made on %s were not synced: %s; redo them' % (a.leaving, why_))
            # the decision is complete: write decision.json BEFORE the commit (atomic, like verify.txt), so a stage killed at the rotator's timeout or crashing anywhere from the commit on
            # still leaves the not-synced seats the commit is about to record as dismissed. A write that fails is said on stderr, never swallowed.
            try:
                dj = os.path.join(gdir, DECISION)
                write_text(dj + '.tmp', jdump({'target': a.target, 'gen': gen, 'not_synced': sorted(set(plan.not_synced_seats)), 'dismissed': sorted(set(plan.dismissed_seats))}))
                os.replace(dj + '.tmp', dj)
            except OSError as e:
                sys.stderr.write('sidebar-sync: could not write %s (%s); the not-synced seats are in result.json only\n' % (DECISION, e))
            write_state(spath, plan.state)          # THE COMMIT: the merged departures and what was read from the target; nothing here depends on the install
            n = len(plan.adds) + len(plan.removes)
            if plan.new_list is not None:
                changed = set(plan.new_list) != set(plan.old_list)
                if changed:
                    try:
                        man = stage_databases(seats_root, a.target, gdir, plan.new_list, plan.old_list, tp, guards)
                        write_text(os.path.join(gdir, 'baseline.json'), jdump(baseline_obj(gen, plan.new_list, man)))
                        config_outcome, config_pair = prepare_config(app_dir, plan.new_list, gdir, 'config.json', 'staged'), 'staged'
                    except Skip as e:
                        plan.skips.append(str(e))
                        n = 0
                if config_outcome.startswith('refused'):
                    plan.lines.append(config_outcome)
            if plan.skips:
                res = {'status': 'skipped', 'n': 0, 'reason': plan.skips[0]}
            else:
                res = {'status': 'synced' if n else 'nothing', 'n': n, 'reason': ''}
    except Skip as e:
        res = {'status': 'skipped', 'n': 0, 'reason': str(e)}
        for f in ('baseline.json', 'config.json'):          # the stash pair's baseline and config stay (they were made first)
            try:
                os.unlink(os.path.join(gdir, f))
            except OSError:
                pass
        for rel in (LS_DIR[0], IDB_DIR[0]):
            shutil.rmtree(os.path.join(gdir, rel), ignore_errors=True)
        config_outcome, config_pair = stash_cfg
        if plan is None:
            plan = Plan()
        plan.skips.append(str(e))
    text = report_text(plan, a.target, a.leaving) if plan else ''
    write_text(os.path.join(gdir, 'report.txt'), text)
    # the rotator installs a staged pair only when this names ITS target, ITS generation and the pair that exists
    res.update({'config': config_outcome, 'config_pair': config_pair, 'not_synced': sorted(set(plan.not_synced_seats)) if plan else [],
                'dismissed': sorted(set(plan.dismissed_seats)) if plan else []})
    res.update({'target': a.target, 'gen': gen, 'pair': 'staged' if (os.path.isdir(os.path.join(gdir, LS_DIR[0])) and os.path.isdir(os.path.join(gdir, IDB_DIR[0]))
                                                                      and os.path.exists(os.path.join(gdir, 'baseline.json'))) else 'stash'})
    write_text(os.path.join(gdir, 'result.json'), jdump(res))
    print(summary_line(res, os.path.join(gdir, 'report.txt')))
    return 0


def summary_line(res, report):
    ns = res.get('not_synced') or []
    tail = '; edits on %s not synced - see %s' % (', '.join(ns), report) if ns else ''
    if res['status'] == 'synced':
        return 'Sidebar: synced %d pins%s' % (res['n'], tail if tail else '.')
    if res['status'] == 'nothing':
        return 'Sidebar: nothing to sync%s' % (tail if tail else '.')
    return 'Sidebar: skipped (%s) - see %s' % (res['reason'], report)


# ---- dry run -------------------------------------------------------------------------------------------------------------------

def snapshot_live(app_dir, dest):
    """Copy the live app's two leveldb dirs (the app may be open: LOCK and other busy files are skipped)."""
    out = []
    for rel in (LS_DIR, IDB_DIR):
        src = os.path.join(app_dir, *rel)
        dst = os.path.join(dest, *rel)
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns('LOCK'), ignore_dangling_symlinks=True)
        out.append(dst)
    return out[0], out[1]


def snapshot_live_locked(seats_root, app_dir, dest):
    """snapshot_live under the SEAT lock (.seat-write.lock, RECOPY_WAIT): the copy holds handles on the live leveldb files without FILE_SHARE_DELETE, which could make a switch's
    move-aside of those folders fail. Skip when the lock stays busy; the lock is released as soon as the copy is done."""
    with Lock(os.path.join(seats_root, '.seat-write.lock'), wait=RECOPY_WAIT, why='a seat switch, capture or keep-alive holds the seat lock; try again'):
        return snapshot_live(app_dir, dest)


def read_live_account(app_dir):
    """The account uuid in the live config.json ('' when it names none: logged out). Raises OSError / ValueError / AttributeError when the file cannot be read."""
    return jread(os.path.join(app_dir, 'config.json')).get('lastKnownAccountUuid') or ''


def same_uuid(x, y):
    """Two account uuids are the same account when they differ at most in case (the rotator compares with PowerShell -eq / -ne, which ignore case)."""
    return isinstance(x, str) and isinstance(y, str) and x.casefold() == y.casefold()


def live_account(app_dir):
    try:
        return read_live_account(app_dir)
    except (OSError, ValueError, AttributeError):
        return ''


def live_created(app_dir):
    """The live leveldb dirs' creation times (Windows file time as an int), what the rotator records in a departure checkpoint.
    st_birthtime_ns is used when the os.stat result has it, otherwise st_ctime_ns, which is the creation time on Windows (elsewhere it is the inode change
    time, so off Windows this only serves the tests). Both match Get-LiveCreation's CreationTimeUtc.ToFileTimeUtc()."""
    def ft(p):
        st = os.stat(p)
        ns = st.st_birthtime_ns if hasattr(st, 'st_birthtime_ns') else st.st_ctime_ns
        return int(ns // 100 + 116444736000000000)
    return {k: ft(os.path.join(app_dir, *rel)) for k, rel in (('ls', LS_DIR), ('idb', IDB_DIR))}


def run_dry(a):
    # A PREVIEW that reports what the rotator would do without chasing every rule of it. It covers only seats with an owner-uuid.txt (a seat known to the rotator only by its meta.txt is not mirrored). In the rotator's
    # order: (1) the target is resolved case-insensitively against the seat folders and must be a seat with an owner (a folder with NO owner-uuid.txt: "has no owner-uuid.txt", exit 1; one whose owner-uuid.txt EXISTS but is empty: a REFUSAL like the rotator's, exit 1; an unreadable one: its own message, exit 1; --leaving gets the same three, exit 2); (2) the target's stash login: a NON-EMPTY lastKnownAccountUuid that is another account's REFUSES the
    # real switch even when the target is the live seat (Test-SwitchTarget runs before the rotator's $same path); (3) the target is the live seat (a failed-install record cancels this: nothing is the live seat
    # then): a switch to it stages nothing; (4) a missing, unreadable or empty stash login refuses the real switch; (5) a failed-install record: no seat is re-captured and no sidebar changes are staged; (6) a live login
    # that matches no seat with an owner: the rotator stages nothing for it. Uuids compare case-insensitively (PowerShell -ne). A --leaving seat other than the live one needs --leaving-stash.
    seats = list_seats(a.seats)
    try:
        folders = [n for n in os.listdir(a.seats) if not n.startswith('.') and os.path.isdir(os.path.join(a.seats, n))]
    except OSError:
        folders = []
    t = next((n for n in folders if n.casefold() == a.target.casefold()), None)
    if t is None:
        print('dry run: %s is not a seat with an owner-uuid.txt' % a.target)
        return 1
    if t not in seats:
        why = owner_file_state(a.seats, t)
        if why == 'empty':          # the rotator's Test-SwitchTarget REFUSES a seat whose owner-uuid.txt exists but is empty
            print('dry run: a switch to %s is refused: its owner-uuid.txt is empty (re-capture it)' % t)
        elif why == 'unreadable':
            print('dry run: a switch to %s cannot be previewed: its owner-uuid.txt cannot be read (re-capture it)' % t)
        else:
            print('dry run: %s has no owner-uuid.txt; the dry run covers only seats with an owner' % t)
        return 1
    a.target = t
    failed_record = os.path.exists(os.path.join(a.seats, '.install-failed.json'))
    uuid = live_account(a.app)
    live_seat = next((s for s, u in seats.items() if uuid and u.casefold() == uuid.casefold()), '')
    lv = next((s for s in seats if a.leaving and s.casefold() == a.leaving.casefold()), '')
    if a.leaving and not lv:
        lf = next((n for n in folders if n.casefold() == a.leaving.casefold()), None)
        why = owner_file_state(a.seats, lf) if lf else 'missing'
        if why == 'empty':
            print('--leaving %s: its owner-uuid.txt is empty, so the rotator would not accept it as a seat (re-capture it); the dry run covers only seats with an owner' % lf)
        elif why == 'unreadable':
            print('--leaving %s: its owner-uuid.txt cannot be read; the dry run covers only seats with an owner' % lf)
        else:
            print('--leaving %s is not a seat with an owner-uuid.txt; the dry run covers only seats with an owner' % a.leaving)
        return 2
    if lv and lv.casefold() == a.target.casefold():
        print('--leaving %s is the target; a switch needs a different seat to leave' % lv)
        return 2
    if lv and not a.leaving_stash and lv.casefold() != live_seat.casefold():
        print('--leaving %s is not the live seat; add --leaving-stash to preview from its stash' % a.leaving)
        return 2
    leaving = lv or live_seat
    try:
        stash_uuid = str(jread(os.path.join(a.seats, a.target, 'config.json')).get('lastKnownAccountUuid') or '')
    except (OSError, ValueError, AttributeError):
        stash_uuid = ''
    refused = 'dry run: a switch to %s is refused: its stash holds no login that matches its owner-uuid.txt (re-capture it)' % a.target
    if stash_uuid and stash_uuid.casefold() != seats[a.target].casefold():
        print(refused)
        return 1
    if live_seat.casefold() == a.target.casefold() and not failed_record:
        print('dry run: %s is the seat the app is on: a switch to it stages nothing' % a.target)
        return 0
    if not stash_uuid:
        print(refused)
        return 1
    if failed_record:
        print('dry run: a failed-install record exists; the next switch re-captures no seat and stages no sidebar changes (see claude-app-rotator --status)')
        return 0
    if not leaving:
        print('dry run: the live login matches no seat with an owner-uuid.txt; the switch will stage nothing for it' if uuid else
              'dry run: the live profile has no login (signed out); the switch will stage nothing')
        return 0
    tmp = tempfile.mkdtemp(prefix='sidebar-dry-')
    try:
        extra = {}
        snap_failed = False
        if leaving and not a.leaving_stash:
            try:
                extra[leaving] = snapshot_live_locked(a.seats, a.app, tmp)
            except Skip as e:
                print('dry run: %s' % e)
                return 1
            except (OSError, shutil.Error) as e:
                snap_failed = True
                print('dry run: the live databases could not be copied (%s): the departure is not read' % e)
        with HistLock(os.path.join(a.seats, HIST_LOCK), wait=5):
            state = load_state(os.path.join(a.seats, STATE))
            markers = load_markers(a.seats, seats)
            if snap_failed:             # no live snapshot of the leaving seat: its OLD marker belongs to a previous visit and must not be previewed as this departure
                markers.pop(leaving, None)
            if leaving in extra:        # the marker the rotator would write at this departure: the seat's baseline as it is now, the live creation times
                try:
                    base = jread(os.path.join(a.seats, leaving, BASELINE))
                except (OSError, ValueError):
                    base = None
                markers[leaving] = {'dep': 'dry-run', 'at': now_filetime(), 'baseline': base, 'created': live_created(a.app)}
                markers[leaving]['_pending_dropped'] = pending_dropped_for(load_pending_dropped(a.seats), leaving, markers[leaving])
            views, stash = gather(a.seats, a.app, seats, a.target, state, markers, leaving=leaving, extra=extra)
            plan = compute(seats, views, state, markers, stash, a.target, 'dry')
            sys.stdout.write(report_text(plan, a.target, leaving, dry=True))
        return 0
    except Skip as e:
        print('dry run skipped: %s' % e)
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---- verify ---------------------------------------------------------------------------------------------------------------------

def app_pids():
    """PIDs of the desktop app by install path (the same two patterns the rotator's Get-AppProcs matches); Windows only."""
    if os.name != 'nt':
        return []
    import ctypes
    from ctypes import wintypes
    k, ps = ctypes.windll.kernel32, ctypes.windll.psapi
    arr = (wintypes.DWORD * 8192)()
    need = wintypes.DWORD()
    if not ps.EnumProcesses(arr, ctypes.sizeof(arr), ctypes.byref(need)):
        return []
    out = []
    for pid in arr[:need.value // 4]:
        h = k.OpenProcess(0x1000, False, pid)
        if not h:
            continue
        try:
            buf = ctypes.create_unicode_buffer(1024)
            n = wintypes.DWORD(1024)
            if k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                p = buf.value.lower()
                if fnmatch.fnmatch(p, '*\\windowsapps\\claude_*\\app\\claude.exe') or fnmatch.fnmatch(p, '*\\anthropicclaude\\*\\claude.exe'):
                    out.append(pid)
        finally:
            k.CloseHandle(h)
    return out


INSTALL = 'install.json'


def read_install(a):
    '''<gen>/install.json, written by the rotator after the install: {gen, target, pair, pins, created}. It is the identity and the expected pins of THIS
    install, separate from the baseline (whose gen and pins can belong to an older lineage that a stash-pair install continued). None if absent or not ours.'''
    try:
        j = jread(os.path.join(a.seats, WORK, a.gen, INSTALL))
    except (OSError, ValueError):
        return None
    return j if isinstance(j, dict) and j.get('gen') == a.gen and j.get('target') == a.target and isinstance(j.get('pins'), list) else None


SAFE_GEN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z')
GEN_NAME = re.compile(r'^\d{8}-\d{6}(-[0-9a-f]{4,12})?\Z')


def _gen_key(path):
    st = os.stat(path)
    return (getattr(st, 'st_birthtime_ns', st.st_ctime_ns), os.path.basename(path))


def _later_gen(a):
    '''The name of a LATER activation of this seat, else None. A generation counts when it is newer than this check's (creation time, then name, the order of the
    rotator's Get-GenDirs) AND (1) its install.json names this check's target seat (a later switch into this seat that went through), or (2) this seat's
    sidebar-departure.json has a `dep` naming a generation newer than this check's (a switch away from this seat started; a switch that REFUSES before it re-captures the seat (its login file could not be saved) puts back the marker it replaced; a refusal after the re-capture and the stage keeps the new marker, because the committed state references its dep). An aborted or refused switch, or a
    switch to another seat, leaves neither and does not count. An entry that cannot be read or stat'ed is skipped.'''
    wd = os.path.join(a.seats, WORK)
    try:
        mine = _gen_key(os.path.join(wd, a.gen))
        names = os.listdir(wd)
    except OSError:
        return None
    dep = None
    try:
        dep = jread(os.path.join(a.seats, a.target, DEPARTURE)).get('dep')
    except (OSError, ValueError, AttributeError):
        pass
    for n in sorted(names):
        if n == a.gen or not GEN_NAME.match(n):
            continue
        try:
            if _gen_key(os.path.join(wd, n)) <= mine:
                continue
            if n == dep:
                return n
            j = jread(os.path.join(wd, n, INSTALL))
            if isinstance(j, dict) and j.get('target') == a.target:
                return n
        except (OSError, ValueError, AttributeError):
            continue
    if isinstance(dep, str) and GEN_NAME.match(dep):          # a departure whose generation directory is gone or not newer by time: its name decides
        try:
            if _gen_key(os.path.join(wd, dep)) > mine:
                return dep
        except OSError:
            if dep > a.gen:
                return dep
    return None


def _overtaken_or(a, failure):
    '''('superseded', ...) when a later switch took this seat over, else the failure.'''
    g = _later_gen(a)
    return ('superseded', 'superseded: a later switch took this seat over (%s)' % g) if g else ('failed', failure)


def _supersession(a, seats, inst, sleep=time.sleep):
    '''None while this install is still the live one, else (kind, text) for verify.txt:
      ('superseded', ...)  silent at the next switch: (1) the app is no longer on the target's login, (2) the baseline on disk is no longer this install's (a later
                           switch rewrote it), or (3) a creation-time difference, an unreadable baseline/live state or an unreadable live login while a LATER ACTIVATION of this seat exists (a
                           newer generation whose install.json names this seat, or a sidebar-departure.json `dep` naming a newer generation: a switch into or away from
                           this seat; an aborted switch or one to another seat does not count);
      ('failed', ...)      a check that could not be made, shown as "last check failed", only when no later generation exists: the login and the baseline are this
                           install's but the live databases' creation times differ from the install's (the APP recreated a store after this install: the very
                           failure the check exists for); the baseline or the live state could not be read (3 tries, 1 s apart); the live login could not be read
                           (3 tries, 1 s apart); only when no later activation exists. The login clause: the login read of config.json that names another account (or none).'''
    login = 'superseded: the app is no longer on this seat\'s login from this switch'
    b, err = None, ''
    for attempt in range(3):          # a baseline that is being replaced must not read as "unreadable"
        if attempt:
            sleep(1)
        try:
            b = jread(os.path.join(a.seats, a.target, BASELINE))
            break
        except (OSError, ValueError) as e:
            err = e
    else:
        return _overtaken_or(a, 'could not check (baseline or live state unreadable: %s)' % err)
    acct, err = None, ''
    for attempt in range(3):          # an unreadable config.json must not read as "another login"
        if attempt:
            sleep(1)
        try:
            acct = read_live_account(a.app)
            break
        except (OSError, ValueError, AttributeError) as e:
            err = '%s: %s' % (type(e).__name__, e)
    if acct is None:
        return _overtaken_or(a, 'could not check (the app\'s login could not be read: %s)' % err)
    mine = seats.get(a.target)
    if not isinstance(b, dict) or b.get('created') != inst.get('created'):
        return 'superseded', (login if not same_uuid(acct, mine) else 'superseded: a later switch rewrote this seat\'s baseline')
    if not same_uuid(acct, mine):
        return 'superseded', login
    try:
        lc = live_created(a.app)
    except OSError as e:
        return _overtaken_or(a, 'could not check (baseline or live state unreadable: %s)' % e)
    if lc != inst.get('created'):
        return _overtaken_or(a, 'could not check (the live databases were recreated after this install)')
    return None


def _still_installed(a, seats, inst):
    '''True while this install is still the live one (see _supersession).'''
    return _supersession(a, seats, inst, lambda s_: None) is None          # called under the seat lock: never sleeps there


RECOPY_WAIT = 5            # s: one attempt at the seat lock around a copy of the live databases (see _verify.recopy)
COPY_BUDGET = 90           # s: how long the verify keeps retrying that lock in all (the PowerShell side waits 90 s too) before it ends the check as not made
RECOPY_PAUSE = 0           # s between two attempts (the lock wait itself is the pause; tests set a small value)
NARROW_WAIT = 90          # the PowerShell side waits 90 s for the seat lock (a switch can hold it through the copies)


def narrow_baseline(a, seats, inst, dropped):
    '''The pins the app dropped at launch leave the seat's baseline (pins -= dropped, dropped |= dropped), so the next departure does not read them as unpins
    (dropped_created records which activation they belong to). Under the seat lock, re-checking that this install is still the live one; an absent baseline is never created.
    The dropped set is FIRST recorded in <gen>\\dropped-pending.json (before the lock is waited for, every time): the next departure subtracts it as a set keyed on target + baseline gen +
    creation times, so it is idempotent with a successful narrowing, and it holds when the lock never frees. The record cannot help once the seat's marker for this very activation
    was merged without having read it (the seat was left, and the next stage merged it, before this check got here): every "baseline not narrowed" line then says so
    instead of "recorded ... for the next departure". -> the line for verify.txt.'''
    ids = ', '.join(sorted(dropped))
    unsaved = save_pending_dropped(a, seats, inst, dropped)          # None: saved, else why not
    rec = '; recorded in %s for the next departure' % PENDING_DROPPED if unsaved is None else '; the dropped set was not recorded: %s' % unsaved

    def not_narrowed(why):
        if _marker_already_merged(a, inst):
            return 'missing after launch: %s (baseline not narrowed: %s; the departure was merged (the dropped set was recorded beforehand only if this check reached it first; if pins are missing, re-pin them))' % (ids, why)
        return 'missing after launch: %s (baseline not narrowed: %s%s)' % (ids, why, rec)
    try:
        with Lock(os.path.join(a.seats, '.seat-write.lock'), wait=NARROW_WAIT, why='a seat switch, capture or keep-alive holds the seat lock'):
            if not _still_installed(a, seats, inst):
                return not_narrowed('this install is no longer the live one')
            bp = os.path.join(a.seats, a.target, BASELINE)
            b = jread(bp)
            if not isinstance(b, dict) or not _str_list(b.get('pins')):
                return not_narrowed('the baseline is unreadable')
            # `dropped` belongs to ONE activation: dropped_created = the live creation times of the install that produced it. Drops recorded by an earlier
            # activation (another dropped_created) no longer apply and are replaced; a baseline without dropped_created (old format) keeps its list.
            same = 'dropped_created' not in b or b['dropped_created'] == inst.get('created')
            old = b.get('dropped') if _str_list(b.get('dropped')) and same else []
            b['pins'] = [x for x in b['pins'] if x not in dropped]
            b['dropped'] = sorted(set(old) | dropped)
            b['dropped_created'] = inst.get('created')
            write_text(bp + '.tmp', jdump(b))
            os.replace(bp + '.tmp', bp)
    except (Skip, OSError, ValueError) as e:
        return not_narrowed(str(e))
    return 'missing after launch, not treated as unpins: %s%s' % (ids, ' (recorded in %s for the next departure; the baseline was also narrowed)' % PENDING_DROPPED if unsaved is None else ' (baseline narrowed; the dropped set was not recorded: %s)' % unsaved)


def _marker_already_merged(a, inst):
    '''True when the target's departure marker belongs to THIS activation (its `created` equals the install's) and the state file already records that marker's `dep` as merged.
    Reads both files without the seat lock (the state file is replaced atomically); a marker without a non-empty string `dep` never matches (no None == None); any read failure -> False.'''
    try:
        mk = jread(os.path.join(a.seats, a.target, DEPARTURE))
        dep = mk.get('dep') if isinstance(mk, dict) else None
        if not isinstance(dep, str) or not dep or mk.get('created') != inst.get('created'):
            return False
        return load_state(os.path.join(a.seats, STATE))['seats'].get(a.target, {}).get('dep') == dep
    except (Skip, OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


PENDING_DROPPED = 'dropped-pending.json'


def save_pending_dropped(a, seats, inst, dropped):
    '''The dropped ids are written to <gen>\\dropped-pending.json, with the baseline's gen and the install's creation times, and the next departure's compute treats them as
    dropped, not unpinned (see load_markers). -> None when it was saved, else the REASON it was not (text for verify.txt): "no readable baseline" / "the baseline has no gen" (there is no lineage to key
    the record on, nothing is written) or "could not be written (<err>)". Never raises.'''
    try:
        bgen = None
        try:
            b = jread(os.path.join(a.seats, a.target, BASELINE))
            if not isinstance(b, dict):
                return 'no readable baseline'
            bgen = b.get('gen')
            if not isinstance(bgen, str):
                return 'the baseline has no gen'
        except (OSError, ValueError):
            return 'no readable baseline'
        pp = os.path.join(a.seats, WORK, a.gen, PENDING_DROPPED)
        write_text(pp + '.tmp', jdump({'target': a.target, 'baseline_gen': bgen, 'created': inst.get('created'), 'dropped': sorted(dropped)}))
        os.replace(pp + '.tmp', pp)             # atomic, like verify.txt: the loader reads dropped-pending.json only, never a half-written .tmp
        return None
    except (OSError, ValueError) as e:
        return 'could not be written (%s)' % e


class Superseded(Exception):
    '''the check ends here with this line (raised while a store is being re-copied): the install is no longer the live one, or the check could not be made (its text says which)'''


class Unread(Exception):
    '''a pin store that could not be read cleanly after every re-copy (torn, unreadable, or its copy failed)'''


def run_verify(a, pids=app_pids, sleep=time.sleep):
    gdir = os.path.join(a.seats, WORK, a.gen)
    out = os.path.join(gdir, 'verify.txt')
    head = ['seat %s' % a.target, 'gen %s' % a.gen]

    def done(body, diffs=None):
        text = '\n'.join(head + ['differences=%s' % ('-' if diffs is None else diffs)] + body) + '\n'
        report = body[0] if diffs is None else '%d differences (%s)' % (diffs, '; '.join(body))
        try:
            write_text(out + '.tmp', text)
            os.replace(out + '.tmp', out)        # atomic: a reader sees no verify.txt or the whole one, never half of it
        except OSError as e:
            # best effort, in this order: the REAL text written directly; failing that, a verify.txt that only says it could not check (none at all reads as
            # "still pending" for ever); failing that, nothing. report.txt says what verify.txt ended up saying.
            try:
                write_text(out, text)
            except OSError:
                report = 'could not check (%s)' % e
                try:
                    write_text(out, '\n'.join(head + ['differences=-', report]) + '\n')
                except OSError:
                    pass
        finally:
            try:
                os.unlink(out + '.tmp')
            except OSError:
                pass
        try:
            with open(os.path.join(gdir, 'report.txt'), 'a', encoding='utf-8', newline='\n') as f:
                f.write('last check: %s\n' % report)
        except OSError:
            pass
        return 0

    try:
        return _verify(a, pids, sleep, done)
    except Exception as e:           # whatever escapes: a verify.txt is written when the disk allows (no file would read as "still pending" for ever)
        return done(['could not check (%s: %s)' % (type(e).__name__, e)])


def _verify(a, pids, sleep, done):
    seats = list_seats(a.seats)
    end = time.time() + a.wait
    while not pids():
        if time.time() >= end:
            return done(['the app did not start within %d s' % a.wait])
        sleep(5)
    inst = read_install(a)
    if not inst:
        return done(['could not check (no install record for this switch)'])
    sleep(a.settle)
    why = _supersession(a, seats, inst, sleep)
    if why:
        return done([why[1]])
    tmp = tempfile.mkdtemp(prefix='sidebar-verify-')
    try:
        base = set(inst['pins'])
        lines, diffs, unread, reads = [], 0, 0, {}
        cur = {'ls': None, 'idb': None, 'n': 0}
        copy_err = []

        def recopy():
            """A fresh copy of both live databases; a copy that fails is remembered (the store then reads as not readable) rather than ending the check."""
            cur['n'] += 1
            # The copy holds handles on the live leveldb files without FILE_SHARE_DELETE, which could make a switch's move-aside of those folders fail (the switch refused): so each copy
            # is taken under the SEAT lock. The lock is released as soon as the copy is done: never held across a settle sleep or narrow_baseline's own wait (no self-deadlock).
            # A busy lock proves nothing: a keep-alive, a capture or a --relaunch that aborted all hold it without replacing the install. So it is retried (RECOPY_WAIT at a time) up to
            # COPY_BUDGET in all; after each miss the ordinary supersession check runs (no lock held) and ends the check with ITS reason when it reports one. Only when the budget is spent
            # does the check end, visibly: superseded when a later switch took the seat over (_overtaken_or), else "could not check", which the next switch shows as "last check failed".
            t_end = time.time() + COPY_BUDGET
            while True:
                try:
                    with Lock(os.path.join(a.seats, '.seat-write.lock'), wait=RECOPY_WAIT, why='a seat switch, capture or keep-alive holds the seat lock'):
                        cur['ls'], cur['idb'] = snapshot_live(a.app, os.path.join(tmp, 'copy%d' % cur['n']))
                    copy_err[:] = []
                    return
                except Skip as e:
                    gone = _supersession(a, seats, inst, sleep)
                    if gone:
                        raise Superseded(gone[1])
                    if 'cannot take the sidebar sync lock' in str(e) or time.time() >= t_end:
                        # a lock that cannot be taken for another reason will not free up by waiting; and the budget is spent
                        why_ = str(e).replace('cannot take the sidebar sync lock', '', 1).strip()
                        if why_.startswith('(') and why_.endswith(')'):          # exactly one pair off (Skip wraps the OS error in one), never a run of them
                            why_ = why_[1:-1]
                        what = ('the seat lock stayed busy for %d s when the live databases were to be copied' % COPY_BUDGET) if 'cannot take' not in str(e) else \
                               ('the seat lock could not be taken when the live databases were to be copied (%s)' % why_)
                        raise Superseded(_overtaken_or(a, 'could not check: %s' % what)[1])
                    if RECOPY_PAUSE:
                        time.sleep(RECOPY_PAUSE)
                except (OSError, shutil.Error) as e:
                    cur['ls'] = cur['idb'] = None
                    copy_err[:] = [str(e)]
                    return
        try:
            recopy()
        except Superseded as e:
            return done([str(e)])
        why = _supersession(a, seats, inst, sleep)
        if why:
            return done([why[1]])

        def seen_drops_note():
            '''The check is ending early (superseded, or the seat lock stayed busy at a re-copy) AFTER some store was already read cleanly: a pin missing from a store that was read
            is still a drop, so it is recorded in dropped-pending.json (no lock needed; same keying) rather than discarded. -> the text to add to the ending line, or ''.
            The record is ALWAYS saved when the seat has a baseline: it is matched at the next departure against the departure MARKER's `created` (taken before the move-aside), not the
            current live databases, so even after a later switch changed the live creation times it can still match (a record that never matches is harmless). When the marker of this very
            activation is already merged the record cannot help: the line says so (the same caveat as narrow_baseline's "baseline not narrowed" lines), whether or not the save worked.'''
            stores = [n for n in ('Local Storage', 'IndexedDB') if reads.get(n) is not None and (base - reads[n])]
            if not stores:
                return ''
            gone_ = set()
            for n in stores:
                gone_ |= base - reads[n]
            unsaved = save_pending_dropped(a, seats, inst, gone_)          # None: saved, else why not; FIRST, then the merged look (the same order as narrow_baseline)
            merged = _marker_already_merged(a, inst)
            who = ', '.join('%s (%s)' % (i, ' and '.join(n for n in stores if i not in reads[n])) for i in sorted(gone_))
            note = '; dropped %s' % who + (' recorded in %s' % PENDING_DROPPED if unsaved is None else ' not recorded: %s' % ('the seat has no readable baseline' if unsaved == 'no readable baseline' else unsaved))
            if merged:
                note += '; the departure was merged (the dropped set was recorded beforehand only if this check reached it first; if pins are missing, re-pin them)'
            return note

        def read_store(kind):
            """The store's pins from a CLEAN snapshot. A torn one (the app was mid-write when it was copied), a store that does not read (missing table, bad block)
            or a copy that fails is copied again, up to 2 more times; still not -> Unread(why)."""
            why = ''
            for attempt in range(3):
                if attempt:
                    sleep(2)
                    recopy()
                    gone = _supersession(a, seats, inst, sleep)
                    if gone:                 # a switch or a restart happened meanwhile: the same outcome as the first check
                        raise Superseded(gone[1])
                if cur[kind] is None:
                    why = 'copy failed: %s' % (copy_err[0] if copy_err else '?')
                    continue
                try:
                    if kind == 'ls':
                        j, snap = read_ls_pins(cur['ls'])
                        got = j['value']
                    else:
                        j, _, _, snap = read_idb_pins(cur['idb'])
                        got = j['state']['starredIds']
                except (L.LdbError, OSError, ValueError, KeyError, TypeError) as e:
                    why = 'not readable: %s' % e
                    continue
                if snap.clean:
                    return got
                why = 'snapshot torn while the app wrote'
            raise Unread(why)
        def read_config():
            """The config's pin list. A file that cannot be read or parsed (the app or an editor is writing it) is retried twice after a pause, then the config is
            unread. A readable config WITHOUT the pin key (KeyError / TypeError) is a real difference, not an unread store."""
            why = ''
            for attempt in range(3):
                if attempt:
                    sleep(1)
                try:
                    cfg = jread(os.path.join(a.app, 'claude_desktop_config.json'))
                except (OSError, ValueError) as e:
                    why = '%s: %s' % (type(e).__name__, e)
                    continue
                return cfg['preferences']['epitaxyPrefs'][CFG_PIN]
            raise Unread(why)
        for name, fn in (('Local Storage', lambda: read_store('ls')), ('IndexedDB', lambda: read_store('idb')), ('config', read_config)):
            try:
                got = set(fn())
                ok = got == base
            except Superseded as e:
                return done([str(e) + seen_drops_note()])
            except Unread as e:          # not a difference, never evidence that a pin is missing, but the check is NOT clean
                reads[name] = None
                unread += 1
                lines.append('%s: could not read (%s)' % (name, e))
                continue
            except (L.LdbError, OSError, ValueError, KeyError, TypeError):     # a pin list that is not a list of strings (the stores raise LdbError themselves)
                ok, got = False, None
            reads[name] = got
            if not ok:
                diffs += 1
            lines.append('%s: %s' % (name, 'OK' if ok else 'DIFFERS (app revert or an edit within %d s)' % a.settle))
        why = _supersession(a, seats, inst, sleep)          # nothing may have changed while the stores were read: the same outcome as the first check
        if why:
            return done([why[1] + seen_drops_note()])
        # a pin the app dropped at launch (in the install, missing from Local Storage or IndexedDB) must not be read at the next departure as the user's unpin
        dropped = set()
        for name in ('Local Storage', 'IndexedDB'):
            if reads.get(name) is not None:
                dropped |= base - reads[name]
        if dropped:
            lines.append(narrow_baseline(a, seats, inst, dropped))
        if unread:        # a check that did not read every pin store is incomplete, never clean: differences=- (the next switch says "last check failed")
            return done(['incomplete: %d of the 3 stores (Local Storage, IndexedDB, config) could not be read (%d differences in what was read)' % (unread, diffs)] + lines)
        return done(lines, diffs)
    except (OSError, ValueError, KeyError, L.LdbError, shutil.Error) as e:
        return done(['could not check (%s)' % e])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---- explicit confirmation and reset --------------------------------------------------------------------------------------------

def run_confirm_unpin(a):
    """Accept only a current, explicitly named hold. Never write the stashes, profile, markers or a later generation."""
    seat = a.confirm_unpin_all
    path = os.path.join(a.seats, STATE)
    stale = 'no matching unpin-all decision remains; check the pins and redo the edit if needed'
    try:
        with Lock(os.path.join(a.seats, '.seat-write.lock'), wait=0, why='seat lock busy'), \
                Lock(os.path.join(a.seats, SYNC_LOCK), wait=0), HistLock(os.path.join(a.seats, HIST_LOCK), wait=0):
            state = load_state(path)
            seats = list_seats(a.seats)
            seen = state['seats'].get(seat, {})
            hold = seen.get('held_unpin')
            if (seat not in seats or state.get('gen') != a.gen or seen.get('dep') != a.gen or seen.get('observed') != []
                    or not isinstance(hold, dict) or not _str_list(hold.get('ids')) or len(set(hold['ids'])) < 2):
                raise Skip(stale)
            a.target = hold.get('target')
            if (not isinstance(a.target, str) or a.target not in seats or a.target == seat
                    or not read_install(a) or os.path.exists(os.path.join(a.seats, '.install-failed.json'))
                    or _later_gen(a) or not same_uuid(live_account(a.app), seats[a.target])):
                raise Skip(stale)
            source = os.path.join(a.seats, seat)
            m = load_markers(a.seats, {seat: seats[seat]}).get(seat)
            sp = read_pins(*seat_dirs(source))
            if (not m or m['dep'] != a.gen or not sp.ok or sp.pins or check_marker(m, sp)
                    or m['baseline']['gen'] != seen.get('base') or m['baseline'] != jread(os.path.join(source, BASELINE))
                    or not same_uuid(live_account(source), seats[seat])):
                raise Skip(stale)
            view = read_view(a.app, seats[seat])
            effective = set(hold['ids'])
            if held_unpin(seats, seat, a.target, m, sp, effective, view) != hold:
                raise Skip(stale)
            changes = departure_changes(view, effective, set(), state['pins'])
            state['pins'].update(changes)
            del seen['held_unpin']
            write_state(path, state)
    except (Skip, OSError, ValueError) as e:
        print('unpin-all refused: %s' % e)
        return 1
    print('Confirmed %d unpins. They apply as each seat is next entered; the open app was not changed.' % len(changes))
    return 0


def run_forget(a):
    seats = list_seats(a.seats)
    if a.forget not in seats:
        print('forget: %s is not a seat' % a.forget)
        return 1
    d = os.path.join(a.seats, a.forget)
    try:
        with Lock(os.path.join(a.seats, '.seat-write.lock'), wait=0, why='a seat switch, capture or keep-alive holds the seat lock'):
            for f in (BASELINE, DEPARTURE):
                try:
                    os.unlink(os.path.join(d, f))
                except FileNotFoundError:
                    pass
    except Skip as e:
        print('forget refused: %s; try again when it has finished' % e)
        return 1
    print('forgot the sidebar baseline and departure marker of seat %s (its next departure has nothing to compare and contributes nothing; its pins sync again after the next switch in)' % a.forget)
    return 0


def run_reset(a):
    '''--reset: every seat's baseline and departure marker go, then the state file and its .tmp LAST (a state file deleted alone replays every old marker). Under the
    seat lock (wait 0); every non-dot seat directory counts, not only those list_seats knows (a legacy seat captured without owner-uuid.txt gets no marker any more, but may still hold a baseline or marker from an earlier version).'''
    try:
        with Lock(os.path.join(a.seats, '.seat-write.lock'), wait=0, why='a seat switch, capture or keep-alive holds the seat lock'):
            for name in sorted(os.listdir(a.seats)):
                d = os.path.join(a.seats, name)
                if name.startswith('.') or not os.path.isdir(d):
                    continue
                for f in (BASELINE, DEPARTURE):
                    try:
                        os.unlink(os.path.join(d, f))
                    except FileNotFoundError:
                        pass
            for f in (STATE, STATE + '.tmp'):
                try:
                    os.unlink(os.path.join(a.seats, f))
                except FileNotFoundError:
                    pass
    except Skip as e:
        print('reset refused: %s; try again when it has finished' % e)
        return 1
    except OSError as e:
        print('reset stopped (%s); run it again' % e)
        return 1
    print("reset: every seat's sidebar baseline and departure marker and the global state are gone; the next stage starts from the entered seat's own pins")
    return 0


# ---- journey helpers (journey-sidebar-sync.ps1; read-only) --------------------------------------------------------------------

def run_journey(a):
    """--journey pick --leaving C --target D: JSON {pick, nocopy}: a session with a copy on both seats, unpinned on both (pick), and one pinned on
    the leaving seat with no copy on the target (nocopy). --journey stores --target SEAT --cli CLI: JSON, per pin store of the LIVE app (read from a
    snapshot copy), whether that session is pinned there."""
    seats = list_seats(a.seats)
    tmp = tempfile.mkdtemp(prefix='sidebar-journey-')
    try:
        if a.journey == 'pick':
            def seat_view(s, live):
                v = read_view(a.app, seats[s])
                ls, idb = snapshot_live_locked(a.seats, a.app, tmp) if live else seat_dirs(os.path.join(a.seats, s))
                return v, read_pins(ls, idb)
            lv, lp = seat_view(a.leaving, True)
            tv, tp = seat_view(a.target, False)
            out = {'pick': None, 'nocopy': None}
            if lp.ok and tp.ok:
                lset, tset = set(lp.pins), set(tp.pins)
                for cli, copies in sorted(lv.by_cli.items(), key=lambda kv: -max(r.last for r in kv[1])):
                    pinned_l = bool(lv.sids(cli) & lset)
                    if cli in tv.by_cli and not pinned_l and not (tv.sids(cli) & tset) and out['pick'] is None:
                        out['pick'] = {'cli': cli, 'title': copies[0].title}
                    if cli not in tv.by_cli and pinned_l and out['nocopy'] is None:
                        out['nocopy'] = {'cli': cli, 'title': copies[0].title}
            print(json.dumps(out))
            return 0
        live_u = live_account(a.app)
        seat = next((s for s, u in seats.items() if live_u and same_uuid(u, live_u)), '')
        v = read_view(a.app, seats[seat]) if seat else View({})
        ls, idb = snapshot_live_locked(a.seats, a.app, tmp)
        sids = v.sids(a.cli)
        res = {'seat': seat}
        for name, fn in (('Local Storage', lambda: read_ls_pins(ls)[0]['value']), ('IndexedDB', lambda: read_idb_pins(idb)[0]['state']['starredIds']),
                         ('config', lambda: jread(os.path.join(a.app, 'claude_desktop_config.json'))['preferences']['epitaxyPrefs'][CFG_PIN])):
            try:
                res[name] = bool(sids & set(fn()))
            except (L.LdbError, OSError, ValueError, KeyError, TypeError):
                res[name] = None
        print(json.dumps(res))
        return 0
    except Skip as e:
        print(e)
        return 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---- main -------------------------------------------------------------------------------------------------------------------------

def main(argv=None):
    p = argparse.ArgumentParser(prog='sidebar-sync.py')
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument('--confirm-unpin-all', metavar='SEAT', help='confirm held unpins from one successful switch (requires --gen)')
    g.add_argument('--stage', action='store_true')
    g.add_argument('--verify', action='store_true')
    g.add_argument('--dry-run', action='store_true')
    g.add_argument('--forget', metavar='SEAT')
    g.add_argument('--reset', action='store_true', help="drop every seat's baseline and marker, then the global state")
    g.add_argument('--journey', choices=('pick', 'stores'), help='read-only helpers for journey-sidebar-sync.ps1')
    p.add_argument('--leaving', default='')
    p.add_argument('--target', default='')
    p.add_argument('--gen', default='')
    p.add_argument('--root', help='sandbox root: seats in <root>\\seats, the app folder in <root>\\app')
    p.add_argument('--seats', help='seat root (default ~\\.claude-app-seats)')
    p.add_argument('--app', help='app data folder (default %%APPDATA%%\\Claude)')
    p.add_argument('--settle', type=int, default=75, help='verify: seconds after the app starts')
    p.add_argument('--wait', type=int, default=1800, help='verify: seconds to wait for the app to start')
    p.add_argument('--cli', default='')
    p.add_argument('--leaving-stash', action='store_true', help='dry run: read the leaving seat from its stash, not a live snapshot')
    a = p.parse_args(argv)
    for st in (sys.stdout, sys.stderr):
        try:
            st.reconfigure(encoding='utf-8', errors='replace')
        except (AttributeError, ValueError):
            pass
    if a.root:
        a.seats, a.app = a.seats or os.path.join(a.root, 'seats'), a.app or os.path.join(a.root, 'app')
    a.seats = a.seats or os.path.join(os.path.expanduser('~'), '.claude-app-seats')
    a.app = a.app or os.path.join(os.environ.get('APPDATA', ''), 'Claude')
    if (a.stage or a.verify) and not (a.gen and a.target):
        p.error('--stage/--verify need --gen and --target')
    # --gen becomes a folder name under the work dir (and --verify reads and writes in it): one plain name, never a path ('../C', 'a\\b', 'C:x', '..'). The rotator's generations (<stamp>-<hex>, GEN_NAME) always pass.
    if (a.stage or a.verify) and not SAFE_GEN.match(a.gen):
        p.error('--gen must be one plain folder name (letters, digits, - and _), not a path: %r' % a.gen)
    if a.confirm_unpin_all is not None and not SAFE_GEN.fullmatch(a.gen):
        p.error('--confirm-unpin-all needs the exact --gen from the switch report')
    if a.stage and not a.leaving:
        p.error('--stage needs --leaving')
    if a.dry_run and not a.target:
        p.error('--dry-run needs --target')
    try:
        if a.stage:
            return run_stage(a)
        if a.verify:
            return run_verify(a)
        if a.dry_run:
            return run_dry(a)
        if a.journey:
            return run_journey(a)
        if a.confirm_unpin_all is not None:
            return run_confirm_unpin(a)
        if a.reset:
            return run_reset(a)
        return run_forget(a)
    except Exception as e:  # shortcut: the rotator treats any nonzero exit as "ran without a result"; the cause goes to stderr
        sys.stderr.write('sidebar-sync: %s: %s\n' % (type(e).__name__, e))
        return 1


if __name__ == '__main__':
    sys.exit(main())
