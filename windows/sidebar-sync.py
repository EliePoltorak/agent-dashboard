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

Python's own writes: the record index (.sidebar-record-index.json, --stage only; it can be deleted at any time), the global state file (one atomic replace, either after the decision and BEFORE any staged copy is built, or on explicit unpin confirmation), <gen>\\, and the one narrowing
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
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # -I drops the script directory from sys.path
import sidebar_ldb as L  # noqa: E402

STATE = '.sidebar-sync-state.json'
WORK = '.sidebar-sync-work'
DECISION = 'decision.json'          # <gen>\decision.json: the not_synced / dismissed (and, groups on, groups_redo) seats, written just BEFORE the state commit (before the databases are staged)
TIMINGS = 'timings.txt'             # <gen>\timings.txt: how long each part of the stage took, one line per finished part
SYNC_LOCK = '.sidebar-sync.lock'
RECORD_INDEX = '.sidebar-record-index.json'      # what the stage read from each chat record, so that an unchanged record is not read again (class RecordIndex)
INDEX_HEAD = 'sidebar-record-index 1 '           # its first line: this, then the SHA-256 of the rest. Raise the number when read_record or the entry shape changes
INDEX_SETTLE = 2                                 # s: a record written this recently is not indexed (a second write could leave the same size and time), as in sync-app-history.ps1
INDEX_SAVE = 5                                   # s: how often the index is saved while an account is being read
# the ONE advice for dropped GROUP edits, true on every path (the rotator's $GroupRedoAdvice is the same text). Not on the seat that has them: its next baseline is its own stash, so repeating them there is no change.
# Not in a visit without a confirmed baseline (after a failed install, a refused config, or in the first minutes): its edits are dropped too. It asks for a NEW switch without a problem (to another seat and back: a switch to the seat the app is on saves no baseline) instead of naming words of
# the last line, which is reworded and cut at 80 characters. Five minutes: the check's second group read comes a little after three (--settle + --regroup, plus start-up and lock waits).
GREDO = 'switch to a seat that does not have them yet (if the app is on it now, or that switch reports a problem, switch to another seat and then to it again), leave the app open for five minutes, then make them there'


def gredo_if(seat):
    # Ends every line that names a seat whose group edits MAY have been dropped (its visit was not compared): the same text as Get-GroupRedoIf in claude-app-rotator.ps1.
    return '. If you changed no groups on %s, leave the groups on %s as they are' % (seat, seat)

HIST_LOCK = '.sync-history.lock'
BASELINE, DEPARTURE = 'sidebar-baseline.json', 'sidebar-departure.json'
LS_DIR = ('Local Storage', 'leveldb')
IDB_DIR = ('IndexedDB', 'https_claude.ai_0.indexeddb.leveldb')
LS_PIN_NAME = 'LSS-persisted.starred-local-code-sessions'
CFG_PIN = 'starred-local-code-sessions'
STATE_VERSION = 2
GSTATE = '.sidebar-groups-state.json'     # the group edit log (PR 2); the pin state file and its version 2 are unchanged
GSTATE_VERSION = 1
DF_NAME = 'dframe-store'
PEND_MARK = 'ccd-sync-pending:ccd/' + DF_NAME
PEND_BASE = 'ccd-sync-pending-base:ccd/' + DF_NAME
CFG_GROUPS = 'dframe-group-scopes'         # the app's mirror of every account's groups, in the shared config and (LS_GROUPS) in Local Storage
LS_GROUPS = 'LSS-persisted.' + CFG_GROUPS
BASE_LIMIT = 99000           # the app caps a pending base at 100,000 characters
GPLAN = 'groups-plan.json'   # <gen>\groups-plan.json: what the stage delivered, read by --verify to advance the cursor
# the app's wire names for a scope's group fields and the top-level prefs it syncs (from $F / Lj, claude.ai bundle of 2026-12-13); fixtures/dframe-wire-keys.json pins both lists
WIRE_GROUP = {'groups': 'customGroups', 'assignments': 'customGroupAssignments', 'order': 'customGroupOrder', 'orderedGroups': 'customGroupOrderedIds',
              'filedApart': 'customGroupFiledApart', 'recentsShow': 'customGroupRecentsShow', 'filingStars': 'customGroupFilingStars'}
WIRE_PREFS = ('pinnedOrder', 'homeProjectsPinnedOrder', 'groupByByMode', 'sortByByMode', 'recentsTypeFilter', 'recentsStatusFilter', 'coworkActivityDays',
              'recentsOwnerPick', 'recentsScheduledFilter', 'routinesSidebarPlacement', 'navPinnedIds', 'navPinV')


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
    __slots__ = ('sid', 'cli', 'archived', 'last', 'title', 'org')

    def __init__(self, sid, cli, archived, last, title, org=''):
        self.sid, self.cli, self.archived, self.last, self.title, self.org = sid, cli, archived, last, title, org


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


class RecordIndex:
    """{account: {"<org>/<file>": [size, write time in ns, the read_record fields or null]}}. Only --stage uses it, under the sync lock and the history lock.
    A missing, damaged or older-version file is an empty index: every record is read, as without one."""

    def __init__(self, path, accts):
        self.path, self.accts, self.read = path, {}, 0          # read: how many records the last read_view took from disk
        try:
            with open(path, 'rb') as f:
                head, body = f.readline(), f.read()
            if head.decode('ascii').strip() == INDEX_HEAD + hashlib.sha256(body).hexdigest():
                self.accts = {k: v for k, v in json.loads(body).items() if k in accts}
        except (OSError, ValueError):
            pass

    def put(self, acct, entries):
        """Saved every INDEX_SAVE seconds and after each account, so a stage that is cut off keeps what it read, however large the account. A write that fails costs the next stage time, nothing else."""
        if self.accts.get(acct) == entries:
            return
        self.accts[acct] = entries
        body = json.dumps(self.accts, separators=(',', ':')).encode('ascii')
        try:
            with open(self.path + '.tmp', 'wb') as f:
                f.write((INDEX_HEAD + hashlib.sha256(body).hexdigest() + '\n').encode('ascii') + body)
            os.replace(self.path + '.tmp', self.path)
        except OSError:
            pass


def read_record(p):
    """[sid, cli, archived, last, title] of one record file, None when it names no session. Raises OSError, ValueError or AttributeError when it cannot be read."""
    j = jread(p)
    cli = j.get('cliSessionId')
    sid = j.get('sessionId') or os.path.splitext(os.path.basename(p))[0]
    if not isinstance(cli, str) or not cli or not isinstance(sid, str):
        return None
    last = j.get('lastActivityAt')
    return [sid, cli, bool(j.get('isArchived')), last if isinstance(last, (int, float)) else 0, str(j.get('title') or sid)]


def read_view(app_dir, acct, index=None):
    """Every org folder of the account: <app>\\claude-code-sessions\\<acct>\\<org>\\local_*.json. Unreadable records are skipped (and never indexed).
    With an `index`, a record whose size and write time are the indexed ones is not opened."""
    recs, entries, read = {}, {}, 0
    old = index.accts.get(acct, {}) if index else {}
    saved = time.monotonic()
    for p in glob.glob(os.path.join(app_dir, 'claude-code-sessions', acct, '*', 'local_*.json')):
        org = os.path.basename(os.path.dirname(p))
        key = org + '/' + os.path.basename(p)
        try:
            st = os.stat(p)                      # before the read: a write in between leaves an entry that no longer matches. Not scandir's copy, which can be stale
            e = old.get(key)
            if not e or e[:2] != [st.st_size, st.st_mtime_ns]:
                read += 1
                e = [st.st_size, st.st_mtime_ns, read_record(p)]
            if time.time() - st.st_mtime >= INDEX_SETTLE:
                entries[key] = e
        except (OSError, ValueError, AttributeError):
            continue
        if e[2]:
            recs[e[2][0]] = Rec(*e[2], org)
        if index and time.monotonic() - saved >= INDEX_SAVE:
            index.put(acct, {**old, **entries})  # the records not reached yet keep their old entries: each is still checked against its file when used
            saved = time.monotonic()
    if index:
        index.read = read
        index.put(acct, entries)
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
        self.g = None                # GPlan when the group part is on


def compute(seats, views, state, markers, stash_pins, target, gen, g=None):
    """The whole decision, from already-read inputs.
    seats {seat: acct}; views {seat: View}; state dict (empty_state() when there is none); markers {seat: marker dict}; stash_pins {seat: Pins}; -> Plan.
    Every marker whose `dep` differs from the state's record of that seat is merged (or dismissed) ONCE, oldest `at` first, and recorded in plan.state.seats.
    g = {'gs': group state, 'dfs': {seat: Df}} turns the group part on (a departure is merged into the group log once, by its own record `gdeps`)."""
    plan = Plan()
    gs = gp = None
    if g is not None:
        gs, gp = copy.deepcopy(g['gs']), GPlan()
        gp.on, plan.g = True, gp

    def ack_unread(s, m):
        """A departure the group state acknowledges WITHOUT reading it: the saved reads of this seat's unacknowledged departures (gpending; this departure's own too: a stage that failed after saving it) are logged now and cleared, so a later
        departure never logs a stale value as the newest. -> the group state to go on with (None when the group half failed: it is dropped as a whole)."""
        gs['gdeps'][s] = m['dep']
        try:
            for pe in [e for e in gs['gpending'].get(s, []) if isinstance(e, dict)]:
                replay_pending(gs, s, seats[s], pe, views[s], m['dep'], gp.lines, gp)
            gs['gpending'].pop(s, None)
        except Exception as e:
            gp.fail(e)
            return None
        return gs
    tview = views[target]
    pins = dict(state['pins'])
    merged = {k: dict(v) for k, v in state['seats'].items()}
    pending = sorted(((m.get('at') if isinstance(m.get('at'), (int, float)) else 0, s, m) for s, m in markers.items()
                      if merged.get(s, {}).get('dep') != m['dep'] or (gs is not None and gs['gdeps'].get(s) != m['dep'])), key=lambda t: (t[0], t[1]))
    for at, s, m in pending:
        pin_p = merged.get(s, {}).get('dep') != m['dep']
        grp_p = gs is not None and gs['gdeps'].get(s) != m['dep']          # a departure the group log has not acknowledged yet (S25: the group state is committed first)
        sp = stash_pins.get(s)
        if m.get('dismissed') is True and not m.get('bad'):
            # DISMISSED {dep, dismissed: true}, on purpose by the rotator (nothing to sync: no baseline and no live databases at the departure, or the repair path already reported the loss): silent
            if pin_p:
                merged[s] = {'dep': m['dep']}
                plan.lines.append('departure of %s: dismissed on purpose, nothing to merge' % s)
            if grp_p:
                gs = ack_unread(s, m)
            continue
        why = (sp.why if sp else 'its stash was not read') if (sp is None or not sp.ok) else check_marker(m, sp)
        if why:
            if grp_p:
                # a first departure the group state has never read (no gdeps entry, no group baseline: a GROUP fact, whatever the pin state says) is read ADDITIVELY, like the target
                # (S8): a group or a membership is logged only when the log has no op for that key (or only a move into a deleted group, for a group first read here). The read must be CLEAN; a torn one logs nothing and leaves the departure unacknowledged,
                # so the next stage tries again. A malformed baseline on a seat the group state already read keeps the old handling (acknowledged, nothing read).
                mb = m.get('baseline')
                boot = sp is not None and sp.ok and s not in gs['gdeps'] and not (isinstance(mb, dict) and isinstance(mb.get('g'), dict))
                df = g['dfs'].get(s)
                if not boot:
                    gs = ack_unread(s, m)
                elif df is not None and df.ok and df.clean:
                    try:
                        n_before = len(gs['ops'])
                        g_target_unknown(gs, s, seats[s], df, views[s], m['dep'], gp)
                        gs['gdeps'][s] = m['dep']
                        seeded_ = any(o['op'] == 'order' for o in gs['ops'][n_before:])
                        gp.lines.append('groups of %s: its first departure has no baseline; read additively (new groups and memberships the log lacks%s)' % (s, ', and the initial group order' if seeded_ else ''))
                    except Exception as e:
                        gs = None
                        gp.fail(e)
                else:
                    gp.skips.append('groups of %s: its first departure could not be read cleanly (%s); its groups are read after the seat is next entered and left' % (s, df.why if df is not None and not df.ok else 'torn while the app wrote'))
            glost = grp_p and not boot and gs is not None          # acknowledged without being read: whatever was edited in its groups is dropped
            if glost:
                gp.redo.add(s)
            gline = 'group edits made on %s were not synced: %s; %s' % (s, why, GREDO + gredo_if(s))
            if not pin_p:
                if glost:
                    plan.not_synced.append(gline)
                continue
            merged[s] = {'dep': m['dep']}                   # dismissed: it can never become valid, so it is not looked at again
            if why == 'it has no baseline' and s not in state['seats']:
                plan.dismissed_seats.append(s)
                plan.lines.append('first departure of %s: it has no baseline yet (it was never entered through this sync), so there is nothing to compare' % s)
                if glost:
                    plan.not_synced.append(gline)
            else:
                plan.not_synced_seats.append(s)
                plan.not_synced.append('edits made on %s were not synced: %s; redo them%s' % (s, why, '; group edits: ' + GREDO + gredo_if(s) if glost else ''))
            continue
        base = m['baseline']
        if grp_p:
            df = g['dfs'].get(s)
            if df is None or not df.ok:
                gs = ack_unread(s, m)
                if gs is not None:
                    gp.redo.add(s)               # its pins are merged below, so it is no `not_synced` seat
                    plan.not_synced.append('group edits made on %s were not synced: %s; %s' % (s, df.why if df else 'its store was not read', GREDO + gredo_if(s)))
            elif not df.clean:
                # a readable but TORN store (the app was mid-write when it was copied) is no clean evidence: nothing of it reaches the log and the departure stays unacknowledged. A copy that is torn stays torn: its edits are read when the seat is next entered and left
                gp.skips.append('groups of %s: its departure could not be read cleanly (torn while the app wrote); its edits are picked up after the seat is next entered and left' % s)
            else:
                # the baseline's own group fields, whenever it has them (a continued lineage keeps them: the rotator copies the stash baseline's only for an acknowledged departure)
                bsnap = base.get('g') if isinstance(base.get('g'), dict) else {}
                bconf, btouch, bdisp = base.get('gconf') or {}, base.get('gtouched') or {}, base.get('gdisp') or {}
                # departures of this seat the group state saw but never acknowledged (a skipped or interrupted group stage): their intent was saved at the departure itself
                # (gpending), so it is logged FIRST, then this departure's own delta (newest op per key wins: a server restore never becomes a newer op)
                try:
                    for pe in [e for e in gs['gpending'].get(s, []) if isinstance(e, dict) and e.get('dep') != m['dep']]:
                        replay_pending(gs, s, seats[s], pe, views[s], m['dep'], gp.lines, gp)
                    g_departure(gs, s, seats[s], bsnap, bconf, btouch, bdisp, df, views[s], m['dep'], gp.lines, gp)
                    gs['gdeps'][s] = m['dep']
                    gs['gpending'].pop(s, None)
                except Exception as e:           # the group half must never kill the pin stage: it is dropped as a whole (nothing of it committed) and reported
                    gs = None
                    gp.fail(e)
        if not pin_p:
            continue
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
        if gp and gs is not None:
            gp.state, gp.dirty = gs, gs != g['gs']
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
    if gp and gs is not None:
        tdf = g['dfs'].get(target)
        if tdf is None:
            gp.skips.append('groups on %s: its store was not read' % target)
        else:
            try:
                g_stage_target(gs, gp, target, seats[target], tdf, tview, gen, 'stage:' + gen, g.get('installed') or ())
            except Exception as e:               # e.g. a value the store cannot encode: the pins still stage, the group state is not committed (the gids stay as they were)
                gs = None
                gp.fail(e)
        if gs is not None:
            gp.state, gp.dirty = gs, gs != g['gs']
    return plan


# ---- groups (PR 2): sidebar GROUPS across seats --------------------------------------------------------------------------------------
# The design is the plan "sidebar-sync-issue10-groups-plan" (wiki handoffs). A group is carried between seats as an EDIT LOG of ops on canonical group ids (cid),
# kept in .sidebar-groups-state.json; each seat's own group ids (gid) map to cids in `gids`. Only the group part of `dframe-store` is touched; the staged store goes
# in with the app's own offline-edit path (plain pending marker + three-way base), so the app merges it per item into what the server holds.

def wire_length(text):
    """The desktop app checks JavaScript String.length (UTF-16 code units), not Python code points."""
    return len(text.encode('utf-16-le')) // 2


def wire_base(state, scope, sections=False):
    """The app's wire form of `state` for `scope`, as the three-way merge's ancestor. `sections` adds `sidebarSections` (members filtered to the assignment keys,
    as the app's serverPartialize does). shortcut: the app's own normalisation of the section list (EUw) was not readable, so the list goes as stored; the journey proves it live."""
    sc = (state.get('customGroupsByScope') or {}).get(scope) or {}
    out = {w: sc[k] for k, w in WIRE_GROUP.items() if k in sc}
    out.update({k: state[k] for k in WIRE_PREFS if k in state})
    if sections:
        secs = ((state.get('codeSidebarByScope') or {}).get(scope) or {}).get('sections')
        if isinstance(secs, list):
            keys = sc.get('assignments') or {}
            out['sidebarSections'] = [({**x, 'members': [m for m in x['members'] if m in keys]} if isinstance(x, dict) and isinstance(x.get('members'), list) else x) for x in secs]
    return out


def encode_like(old, text):
    """The new Local Storage value in the same one-byte prefix form as the old one (\\x00 UTF-16LE or \\x01 Latin-1), Latin-1 only when it fits."""
    if old and old[0] == 0:
        return b'\x00' + text.encode('utf-16-le')
    return L.ls_encode(text)


def new_cid():
    return 'sg-' + str(uuid.uuid4())


def empty_gstate():
    return {'version': GSTATE_VERSION, 'head': 0, 'ops': [], 'cursor': {}, 'deferred': {}, 'gdeps': {}, 'gids': {}, 'names': {}, 'dead': {}, 'gpending': {}, 'gdel': {}}


def load_gstate(path):
    """The empty group state when the file is absent; the dict when readable; Skip when present but unreadable or of another version (the group part is skipped)."""
    if not os.path.exists(path):
        return empty_gstate()
    try:
        j = jread(path)
        if not isinstance(j, dict) or j.get('version') != GSTATE_VERSION or not isinstance(j.get('ops'), list) or not isinstance(j.get('head'), int):
            raise ValueError('unknown shape')
        for k, t in (('cursor', dict), ('deferred', dict), ('gdeps', dict), ('gids', dict), ('names', dict), ('dead', dict)):
            if not isinstance(j.get(k), t):
                raise ValueError('unknown shape')
        if not isinstance(j.setdefault('gpending', {}), dict) or not isinstance(j.setdefault('gdel', {}), dict):
            raise ValueError('unknown shape')
        return j
    except (OSError, ValueError) as e:
        raise Skip('the group state file is unreadable (%s)' % e)


def write_gstate(path, gs):
    tmp = path + '.tmp'
    try:
        text = jdump(gs)
        text.encode('utf-8')                    # strict: a lone surrogate from a store must fail HERE, before anything is committed, not half-way through a write
    except (UnicodeError, ValueError, TypeError) as e:
        raise Skip('the group state cannot be saved (%s: %s)' % (type(e).__name__, e))
    try:
        write_text(tmp, text)
        os.replace(tmp, path)
    except OSError as e:
        raise Skip('the group state could not be written (%s)' % e)


class Df:
    """A seat's `dframe-store` read from its Local Storage (ok False + why when it cannot be used), with the app's own pending-upload marker and base."""

    def __init__(self, ok, why='', obj=None, raw=None, clean=True, marker=None, base=None, mirror=None):
        self.ok, self.why, self.obj, self.raw, self.clean, self.marker, self.base, self.mirror = ok, why, obj, raw, clean, marker, base, mirror


def read_df(ls_dir, guard=None):
    try:
        snap = L.read_snapshot(ls_dir, guard)
    except (L.LdbError, OSError, ValueError) as e:
        return Df(False, 'Local Storage unreadable (%s)' % e)
    if snap.damaged_mid:
        return Df(False, 'Local Storage is damaged mid-file; the app rewrites it in time')
    e = snap.entries.get(L.ls_key(DF_NAME))
    if not e:
        return Df(False, 'it has no %s' % DF_NAME)
    try:
        obj = json.loads(L.ls_decode(e[1]))
        if not isinstance(obj, dict) or not isinstance(obj.get('state'), dict):
            raise ValueError('unknown shape')

        def val(name):
            v = snap.entries.get(L.ls_key(name))
            return (L.ls_decode(v[1]) or None) if v else None
        return Df(True, '', obj, e[1], bool(snap.clean), val(PEND_MARK), val(PEND_BASE), (snap.entries.get(L.ls_key(LS_GROUPS)) or (0, None))[1])
    except (L.LdbError, ValueError) as ex:
        return Df(False, '%s is unreadable (%s)' % (DF_NAME, ex))


def gview(obj, scope):
    """One scope's group data from a dframe-store object: {groups [(gid, name)], names, assign {sid: gid} (code:local_ keys only), order [gid] (groups that have a manual
    section, by section order)}; None when the scope has no usable group entry."""
    st = obj['state']
    cg = (st.get('customGroupsByScope') or {}).get(scope)
    if not isinstance(cg, dict) or not isinstance(cg.get('groups'), list):
        return None
    groups = []
    for g in cg['groups']:
        if not isinstance(g, dict) or not isinstance(g.get('id'), str) or not isinstance(g.get('name'), str):
            return None
        groups.append((g['id'], g['name']))
    asg = cg.get('assignments') if cg.get('assignments') is not None else {}
    if not isinstance(asg, dict):
        return None
    ids = {g for g, _ in groups}
    secs = ((st.get('codeSidebarByScope') or {}).get(scope) or {}).get('sections')
    ordered = []
    if isinstance(secs, list):
        ms = [(x['order'] if isinstance(x.get('order'), (int, float)) else 0, i, x['id']) for i, x in enumerate(secs)
              if isinstance(x, dict) and x.get('kind') == 'manual' and x.get('id') in ids]
        ordered = [g for _, _, g in sorted(ms)]
    return {'groups': groups, 'names': dict(groups), 'order': ordered,
            'assign': {k[len('code:'):]: v for k, v in asg.items() if k.startswith('code:local_') and isinstance(v, str)}}


def own_scopes(obj, acct):
    return sorted(s for s in (obj['state'].get('customGroupsByScope') or {}) if isinstance(s, str) and s.casefold().startswith(acct.casefold() + '/'))


def prune_mirror(mirror, obj, acct, was=None):
    """Drop from the app's groups `mirror` ({scope: {groups, assignments, order}}, in place) every assignment the account's own scopes in the store `obj` no longer hold.
    At launch the app ADDS what a mirror still holds to the store (it never takes a group from it), so a mirror older than the store undoes an un-grouping. A scope whose store holds
    no assignment at all, or held none before the delivery (`was`, the store before it), is left alone (a wipe looks the same), except for the ones this delivery itself took out:
    those `was` still holds. -> changed"""
    changed = False
    for scope in own_scopes(obj, acct):
        s = obj['state']['customGroupsByScope'][scope]
        m = mirror.get(scope) if isinstance(mirror, dict) else None
        asg = m.get('assignments') if isinstance(m, dict) else None
        held = s.get('assignments') if isinstance(s, dict) else None
        if not isinstance(held, dict) or not isinstance(asg, dict):
            continue
        gone = asg.keys() - held.keys()
        w = (was['state'].get('customGroupsByScope') or {}).get(scope) if was is not None else None
        wa = w.get('assignments') if isinstance(w, dict) else None
        wa = wa if isinstance(wa, dict) else {}
        if not held or (was is not None and not wa):          # a store with NO assignments at all (now, or before this delivery added some) is not evidence of un-groupings (it looks like a wiped one): only what this delivery removed goes
            gone &= wa.keys()
        if gone:
            m['assignments'] = {k: v for k, v in asg.items() if k not in gone}
            changed = True
    return changed


def mirror_put(df, obj, acct):
    """[the Local Storage put that brings the seat's own mirror in line with the new store `obj`], or [] when it already is, is absent or is unreadable."""
    try:
        j = json.loads(L.ls_decode(df.mirror)) if df.mirror else None
        if not isinstance(j, dict) or not prune_mirror(j.get('value'), obj, acct, df.obj):
            return []
    except (L.LdbError, ValueError):
        return []
    j['timestamp'] = now_ms()
    return [(L.ls_key(LS_GROUPS), encode_like(df.mirror, json.dumps(j, separators=(',', ':'), ensure_ascii=False)))]


def group_snapshot(obj, acct):
    """The baseline's group part: {scope: {groups: {gid: {name, pos}}, assign: {sid: gid}}} for EVERY scope of the account in the store."""
    out = {}
    for scope in own_scopes(obj, acct):
        v = gview(obj, scope)
        if v is None:
            continue
        pos = {g: i for i, g in enumerate(v['order'])}
        out[scope] = {'groups': {g: {'name': n, 'pos': pos.get(g)} for g, n in v['groups']}, 'assign': {s: g for s, g in v['assign'].items() if g in v['names']}}
    return out


def g_store(obj, acct):
    """The part of a dframe-store the group diff reads, for every scope of the account: groups, assignments, order, and the manual sections' id / kind / order."""
    st = obj['state']
    scopes = own_scopes(obj, acct)
    secs = {}
    for sc in scopes:
        ss = ((st.get('codeSidebarByScope') or {}).get(sc) or {}).get('sections')
        if isinstance(ss, list):
            secs[sc] = {'sections': [{k: x.get(k) for k in ('id', 'kind', 'order')} for x in ss if isinstance(x, dict) and x.get('kind') == 'manual']}
    return {'state': {'customGroupsByScope': {sc: st['customGroupsByScope'][sc] for sc in scopes}, 'codeSidebarByScope': secs}, 'version': 1}


def replay_pending(gs, seat, acct, pe, view, dep, lines, gp):
    """Log one saved departure read (a gpending entry) into the working group state: its delta against the baseline fields it was taken with."""
    return g_departure(gs, seat, acct, pe.get('base') or {}, pe.get('gconf') or {}, pe.get('gtouched') or {}, pe.get('gdisp') or {}, Df(True, '', pe['store'], None, True, marker=pe.get('pend') or None), view, dep, lines, gp)


def save_pending(gs, seat, acct, m, df, view):
    """gpending[seat]: this departure's own group read, saved at the departure itself (the stash can be overwritten by a server restore before the departure is acknowledged).
    One entry per unacknowledged departure, newest last, each self-contained: the store read, and the baseline fields it is to be compared against. A seat keeps the last 3; the oldest
    one pushed out is logged into the group log RIGHT HERE (replayed, the newer entries' values still win on a key both changed, because they are logged after it; a membership in a workspace the baseline has no entry for is the exception: there the op already in the log stands), so no unacknowledged
    edit is lost. -> True when gs changed."""
    b = m['baseline']
    entry = {'dep': m['dep'], 'pend': bool(df.marker or df.base), 'store': g_store(df.obj, acct), 'base': b.get('g') if isinstance(b.get('g'), dict) else {}, 'gconf': b.get('gconf') or {},
             'gtouched': b.get('gtouched') or {}, 'gdisp': b.get('gdisp') or {}}
    cur = [e for e in gs['gpending'].get(seat, []) if isinstance(e, dict)]
    allp = [e for e in cur if e.get('dep') != m['dep']] + [entry]
    new = allp[-3:]
    if new == cur:
        return False
    for pe in allp[:-3]:
        replay_pending(gs, seat, acct, pe, view, m['dep'], [], GPlan())
    gs['gpending'][seat] = new
    return True


def scope_org(scope):
    return scope.split('/', 1)[1] if '/' in scope else ''


def copies_in(view, cli, org):
    return [r for r in view.by_cli.get(cli, []) if r.org.casefold() == org.casefold()]


def pref_gid(copies, assign):
    """The gid of the preferred copy (copies are preferred first) that has an assignment, else None."""
    for r in copies:
        if assign.get(r.sid) is not None:
            return assign[r.sid]
    return None


def held_gid(copies, ba, assign):
    """The gid the session is in now, for a departure read against the baseline `ba`: pref_gid, but when the copy the baseline went by was taken out of its group, only a
    copy put into a group since the baseline counts. None when the others are untouched, in the same group or another (an un-grouping, not a move to the other copy's group)."""
    was = next((r.sid for r in copies if ba.get(r.sid) is not None), None)
    if was and assign.get(was) is None:
        return next((assign[r.sid] for r in copies if assign.get(r.sid) not in (None, ba.get(r.sid))), None)
    return pref_gid(copies, assign)


def stays_out(top, seat, org, cli, copies, ba, assign, gid):
    """For a revival of `gid`: True when the log's newest word on the session is this seat's own un-grouping and all that is in the group is an older second copy (not the preferred
    copy, and none put there since the baseline `ba`), so the revival does not take the session back in."""
    o = top.get(('m', org, cli))
    return o is not None and o['op'] == 'ungroup' and o['from_seat'] == seat and assign.get(copies[0].sid) != gid and not any(assign.get(r.sid) == gid and ba.get(r.sid) != gid for r in copies)


# ---- the edit log ------------------------------------------------------------------------------------------------------------------

def op_keys(o):
    k, org = o['op'], o['org']
    if k == 'create':
        return [('x', org, o['cid'])]          # its name travels in `names` (the latest name of the cid), so a later rename supersedes it without dropping the create
    if k == 'rename':
        return [('n', org, o['cid'])]
    if k == 'delete':
        return [('x', org, o['cid'])]
    if k in ('move', 'ungroup'):
        return [('m', org, o['cli'])]
    return [('o', org)]


def newest_by_key(ops):
    out = {}
    for o in ops:
        for k in op_keys(o):
            if k not in out or o['seq'] > out[k]['seq']:
                out[k] = o
    return out


def deliverable(gs, target, org):
    """The ops to deliver to `target` in `org`, oldest first: per key only the newest op of the whole log counts; not from the target; after its cursor or deferred; a move
    into a cid that is dead at the log head comes as an un-grouping that keeps its `cid`: the session left its older group, and the group it went to is gone."""
    cur = gs['cursor'].get(target, {}).get(org, 0)
    dfr = set(gs['deferred'].get(target, {}).get(org, []))
    dead = set(gs['dead'].get(org, []))
    out = {}
    for o in newest_by_key(gs['ops']).values():
        if o['org'] != org or o['from_seat'] == target or not (o['seq'] > cur or o['seq'] in dfr):
            continue
        if o['op'] == 'move' and o['cid'] in dead:
            o = {**o, 'op': 'ungroup'}
        out[o['seq']] = o
    return [out[k] for k in sorted(out)]


def g_add(gs, org, op, seat, dep, **kw):
    gs['head'] += 1
    o = {'seq': gs['head'], 'org': org, 'op': op, 'from_seat': seat, 'dep': dep}
    o.update({k: v for k, v in kw.items() if v is not None})
    gs['ops'].append(o)
    return o


def g_identity(gs, org, seat, gid, name):
    """-> (cid, is_new). A seat's gid is already mapped, or joins a live cid when EXACTLY ONE live cid in the org has its casefolded name and that cid has no gid on this seat
    (a second 'Maintenance' on one seat stays apart), else a new cid (the caller logs the create). Names differing only in case are the same group (owner rule)."""
    gm = gs['gids'].setdefault(org, {}).setdefault(seat, {})
    if gid in gm:
        return gm[gid], False
    names = gs['names'].setdefault(org, {})
    dead = set(gs['dead'].get(org, []))
    same = [c for c, n in names.items() if c not in dead and n.casefold() == name.casefold()]
    if len(same) == 1 and same[0] not in set(gm.values()):
        gm[gid] = same[0]
        return same[0], False
    cid = new_cid()
    gm[gid] = cid
    names[cid] = name
    return cid, True


class GPlan:
    """The group half of a Plan."""

    def __init__(self):
        self.on = False
        self.state = None            # the new group state (dict) to commit BEFORE the pin state
        self.dirty = False
        self.lines = []              # report lines
        self.skips = []              # why the group part of this stage was skipped
        self.puts = None             # [(key, value)] for the staged Local Storage batch
        self.baseline = None         # group fields for baseline.json
        self.stash_baseline = None   # group fields for baseline-stash.json
        self.plan_file = None        # groups-plan.json
        self.stats = {}              # report counts by kind -> [text]
        self.n = 0
        self.projected = None        # (scope, new obj)
        self.redo = set()            # seats with group edits that did not sync (renames, deletes, un-groupings, a reorder, or a session back in its second copy's group read additively, or a departure acknowledged unread); a seat whose pins did not sync either is in `not_synced` too (or in `dismissed`, for a first departure): result.json `groups_redo`, named on the switch's last line
        self.error = ''              # set when the group half raised: it is dropped as a whole and the stage goes on with the pins

    def fail(self, e):
        """An unexpected error in the group half (not a Skip): nothing of it is committed or staged (the stage continues with the pins only), and it is reported."""
        self.error = '%s: %s' % (type(e).__name__, e)
        self.state, self.dirty, self.puts, self.baseline, self.stash_baseline, self.plan_file, self.projected, self.n, self.stats = None, False, None, None, None, None, None, 0, {}
        self.redo = set()                 # the departure stays unacknowledged: the next stage reads it again and names what it drops
        self.skips.append('%s; the group part of this stage was skipped, the pins were staged as usual' % self.error)

    def stat(self, kind, text):
        self.stats.setdefault(kind, []).append(text)


# ---- departure diff ------------------------------------------------------------------------------------------------------------------

def all_assign_gone(ba, touched_sids, assign, recs):
    """The guard against reading a wipe as un-grouping, shared by the departure and the confirmation: every one of the baseline's assignments that have a record here is gone
    (the set is NON-EMPTY; a delivery that touched all of them does not make the loss evidence), or the untouched ones are a non-empty set and every one of them is gone."""
    mapped = [x for x in ba if x in recs]
    if mapped and all(x not in assign for x in mapped):
        return True
    before = [x for x in mapped if x not in touched_sids]
    return bool(before) and all(x not in assign for x in before)


def g_departure(gs, seat, acct, base, bconf, btouch, bdisp, df, view, dep, lines, gp):
    """Merge one seat's group departure into the working group state `gs`: the seat's stash store `df` against `base` ({scope: {groups, assign}}). `bconf` {scope: bool}
    says which scopes the baseline confirmed (only those may produce renames, deletes, ungroups and order ops: an unconfirmed one is read additively). `btouch` / `bdisp`
    are the baseline's delivered-op and disputed items. -> number of ops added."""
    n0 = gs['head']
    snap = group_snapshot(df.obj, acct)
    for scope in sorted(set(snap) | set(base)):
        org = scope_org(scope)
        v = gview(df.obj, scope) if scope in snap else None
        if v is None:
            lines.append('groups of %s in workspace %s: its store has no group entry for it (no evidence; nothing read)' % (seat, org))
            continue
        b = base.get(scope) or {}
        conf = bool(b) and bconf.get(scope) is True and df.clean
        bg, ba = b.get('groups', {}), b.get('assign', {})
        tch, disp = btouch.get(scope, {}), bdisp.get(scope, {})
        tgids, tsids = set(tch.get('gids', [])), set(tch.get('sids', []))
        gm = gs['gids'].setdefault(org, {}).setdefault(seat, {})
        names = gs['names'].setdefault(org, {})
        dead = gs['dead'].setdefault(org, [])
        new_ops = []

        def add(op, **kw):
            o = g_add(gs, org, op, seat, dep, **kw)
            new_ops.append(o)
            return o
        add_line = None
        if not conf:
            add_line = len(lines)
            lines.append('groups of %s in workspace %s: read additively (new groups and memberships only; the baseline is %s)' % (seat, org, 'missing' if not b else 'unconfirmed'))
            top = newest_by_key(gs['ops'])

            def in_log(key, op):
                # the log's newest op for the item is this seat's own (typically from the saved read of an earlier departure, replayed just before this one) and says what the store shows: that edit did sync
                o = top.get(key)
                return o is not None and o['from_seat'] == seat and o['op'] == op
            # what the last switch itself delivered there and is no longer as delivered: the app may not have kept it, so it is not called the user's edit (`odd`). Not a session that is in another group now: 3. below logs that as a move, in any visit
            renamed = [g for g, i in bg.items() if g in v['names'] and v['names'][g] != i.get('name') and not (in_log(('n', org, gm.get(g)), 'rename') and names.get(gm.get(g)) == v['names'][g])]
            lost = [g for g in bg if g not in v['names'] and not in_log(('x', org, gm.get(g)), 'delete')]
            out = [sid for sid in ba if sid in view.recs and sid not in v['assign'] and not in_log(('m', org, view.recs[sid].cli), 'ungroup')
                   and not (ba[sid] not in v['names'] and (ba[sid] in lost or in_log(('x', org, gm.get(ba[sid])), 'delete')))]          # a missing group stands for its members too, and so does a logged delete: they are not named apart
            undone, odd = [], []
            for items, tset, mine, theirs in ((renamed, tgids, 'renamed groups', 'a group name'), (lost, tgids, 'deleted groups', 'a missing group'), (out, tsids, 'un-grouped sessions', 'a session no longer in its group')):
                if any(x not in tset for x in items):
                    undone.append(mine)
                if any(x in tset for x in items):
                    odd.append(theirs)
            # the relative order of the groups no delivered op touched, as in 4. below; a workspace whose order was never logged gets its order seeded there, so nothing is lost
            now_o = [g for g in v['order'] if g in bg and bg[g].get('pos') is not None and g not in tgids]
            was_o = sorted(now_o, key=lambda g: bg[g]['pos'])
            o_top = top.get(('o', org))
            if o_top is not None and now_o != was_o and disp.get('order') != now_o and not (in_log(('o', org), 'order') and _same_rel_order([gm.get(g) for g in now_o], o_top.get('order'))):
                (odd if tch.get('order') else undone).append('the group order' if tch.get('order') else 'reordered groups')
            if odd and b:
                lines.append('groups on %s are not as the last switch delivered them (%s): either the app did not keep that, or it was changed there and the change was not synced. If you changed nothing there, do nothing. To redo changes of your own: %s' % (seat, ', '.join(odd), GREDO))
                gp.redo.add(seat)
            if undone and b:
                lines.append('edits on %s that undo a synced change were not synced (%s); %s' % (seat, ', '.join(undone), GREDO))
                gp.redo.add(seat)
        unmapped = [sid for sid in v['assign'] if sid not in view.recs]
        if unmapped:
            lines.append('%d group assignment(s) of %s in workspace %s name sessions with no record here: left alone' % (len(unmapped), seat, org))
        # 1. new groups (identity), renames
        gd0 = gs['gdel'].get(org, {}).get(seat, {})
        disp_groups = set(disp.get('groups', []))
        fresh_g = {gid for gid, _ in v['groups'] if gid not in gm}         # groups read on this seat for the first time (as in g_target_unknown)
        for gid, name in v['groups']:
            if gid in disp_groups and gid not in bg:
                continue                                       # the app kept a group a delivered delete removed (disputed): not a new group
            if gid not in bg or gid not in gm:
                cid, is_new = g_identity(gs, org, seat, gid, name)
                if is_new:
                    add('create', cid=cid, name=name)
                    gp.stat('log:created', '%s (%s)' % (name, seat))
                elif gid not in bg:
                    ge = gd0.get(gid)
                    if isinstance(ge, dict) and ge.get('inst') and not ge.get('obs'):
                        lines.append('group %r on %s: a delete of it was installed but not observed; the group is kept. Delete it again on %s if you want it gone' % (name, seat, seat))
                    else:
                        lines.append('group %r on %s joins the group of the same name already synced' % (name, seat))
                    names.setdefault(cid, name)
            elif conf and bg[gid].get('name') != name and disp.get('names', {}).get(gid) != name:
                cid = gm[gid]
                names[cid] = name
                add('rename', cid=cid, name=name)
                gp.stat('log:renamed', '%s -> %s (%s)' % (bg[gid].get('name'), name, seat))
        # 1b. a group a DELIVERED delete was to remove, absent from this baseline: gone from a clean read = landed (done); still there and edited (name, or its members, against what was delivered)
        # = the user edited it on the seat that still has it: revived under the SAME cid with its current full membership (leaving seat wins), and every session the delivered membership
        # had that is no longer in it goes to where it actually is now (a move to its group, or an ungroup when it has none) as a new op, so it beats any older or deferred move
        gd = gs['gdel'].setdefault(org, {}).setdefault(seat, {})
        # the baseline leaves such a group out; for "was this copy put into its group since" (put) the members it was SEEN with at launch count as there before. Not those of a group that is gone
        # (the delete landed: nobody took them out here) or that was installed but never observed
        kept = {gid: set(E.get('members') or []) for gid, E in gd.items() if gid not in bg and gid in v['names'] and isinstance(E, dict)}
        eba = {**{sid: gid for gid, m in kept.items() if gd[gid].get('obs') or not gd[gid].get('inst') for sid in m}, **ba}
        # ... and for "which group is the session in" (held_gid, stays_out) also the members an unobserved one was delivered with and still has. `put` leaves those out: step 3 skips them by `kept`
        wba = {**{sid: gid for gid, m in kept.items() for sid in m if v['assign'].get(sid) == gid}, **eba}
        top_m = newest_by_key(gs['ops'])
        for gid, E in sorted(gd.items()):
            if gid in bg or not df.clean or not isinstance(E, dict):
                continue
            if gid not in v['names']:
                if not (df.marker or df.base):                     # a stash whose staged upload the app never took says nothing about what it will do with the delete
                    gd.pop(gid)
                    gm.pop(gid, None)                              # the delete landed: a later revive of its cid gets a fresh gid here
                continue
            if E.get('inst') and not E.get('obs'):
                continue                                           # installed but never observed at launch: the group stays as it is, nothing is logged for it (the next stage reports it)
            now_m = sorted(sid for sid, g_ in v['assign'].items() if g_ == gid)
            if v['names'][gid] == E.get('name') and now_m == sorted(E.get('members') or []):
                continue
            cid = E['cid']
            gd.pop(gid)
            if cid in dead:
                dead.remove(cid)
            names[cid] = v['names'][gid]
            add('create', cid=cid, name=v['names'][gid])
            add('rename', cid=cid, name=v['names'][gid])   # a seat that never received the delete still holds the old name
            for cli in sorted(view.by_cli):
                cps = copies_in(view, cli, org)
                if cps and held_gid(cps, wba, v['assign']) == gid and not stays_out(top_m, seat, org, cli, cps, wba, v['assign'], gid):
                    add('move', cid=cid, cli=cli)
            for sid in sorted((set(E.get('members') or []) | set(E.get('dmembers') or [])) - set(now_m)):      # the launch members and the delivered ones
                r = view.recs.get(sid)
                cps = copies_in(view, r.cli, org) if r else []
                dest = held_gid(cps, wba, v['assign']) if cps else None
                if dest and dest != gid and dest in gm:
                    add('move', cid=gm[dest], cli=r.cli)
                elif cps and not dest:
                    add('ungroup', cli=r.cli)
            gp.stat('log:revived', '%s (%s edited a group a delivered delete should have removed)' % (v['names'][gid], seat))
        # 2. deleted groups: only from a confirmed, clean read, and never when EVERY baseline group (or every untouched one) is gone at once
        deleted = set()
        untouched = [g for g in bg if g not in tgids]
        gone = [g for g in bg if g not in v['names'] and g not in set(disp.get('dropped', []))]
        if conf:
            if (bg and all(g not in v['names'] for g in bg)) or (untouched and all(g in gone for g in untouched)):
                lines.append('every group of %s in workspace %s is gone at once: not read as deletions (deleting the only or last group of a workspace never syncs)' % (seat, org))
            else:
                for gid in gone:
                    cid = gm.get(gid)
                    if cid:
                        add('delete', cid=cid)
                        deleted.add(gid)
                        if cid not in dead:
                            dead.append(cid)
                        gp.stat('log:deleted', '%s (%s)' % (bg[gid].get('name'), seat))
        # 3. memberships, per (org, cli) across that cli's copies
        all_gone = all_assign_gone(ba, tsids, v['assign'], view.recs)
        if conf and all_gone:
            lines.append('every group assignment of %s in workspace %s is gone at once: not read as un-grouping' % (seat, org))
        left_dead = set()                     # dead cids a session was taken out of on this seat: an edit of that group too
        # a workspace the baseline has no entry for (no group fields at all, or only this workspace missing) has no membership baseline: every membership it holds is UNKNOWN, read
        # additively like the target's (a session the log already has an op for keeps that op, except a move into a deleted group when the seat's group is first read here), never as a new move that beats another seat's edit
        logged = {k for k in newest_by_key(gs['ops']) if k[0] == 'm' and k[1] == org} if not b else set()
        newest_m = newest_by_key(gs['ops'])
        for cli in sorted(view.by_cli):
            cps = copies_in(view, cli, org)
            if not cps:
                continue
            bgid, ngid = pref_gid(cps, ba), held_gid(cps, wba, v['assign'])
            bcid, ncid = gm.get(bgid) if bgid else None, gm.get(ngid) if ngid else None
            put = next((r.sid for r in cps if ngid and v['assign'].get(r.sid) == ngid and eba.get(r.sid) != ngid), None)          # a copy that was put into the group since the baseline
            last = newest_m.get(('m', org, cli))
            # the baseline's group can be the one a second copy sat in: the PREFERRED copy put there too is still a move when the log last said something else (an un-grouping, or another group)
            first = next((r.sid for r in cps if v['assign'].get(r.sid) is not None), None)
            rejoin = bool(b and ncid and ncid == bcid and put and first == put and last is not None and not (last['op'] == 'move' and last['cid'] == ncid))
            if ngid and ncid and (ncid != bcid or rejoin):
                sid = put or next(r.sid for r in cps if v['assign'].get(r.sid) == ngid)
                if disp.get('assign', {}).get(sid) == ngid:
                    continue                                    # the app's own value of a membership a delivered op wanted otherwise: not evidence
                if sid in kept.get(ngid, ()):
                    continue                                    # a member of a group a delivered delete should have removed, as delivered: the app kept it (not seen yet), not an edit; when 1b revived the group it logged its members itself
                if ('m', org, cli) in logged and not (ngid in fresh_g and last['op'] == 'move' and last['cid'] in dead):
                    continue                                    # no baseline for this workspace: the log's op for the session stands
                if rejoin and not conf:
                    # nobody saw what the app showed at launch: it may have put the copy back itself, so this is reported and never logged over the earlier change
                    lines.append('%r is back in the group %r on %s: either the app did not keep an earlier change to it, or it was put back there and that was not synced. If you changed nothing there, do nothing. To redo changes of your own: %s' % (cps[0].title, v['names'].get(ngid), seat, GREDO))
                    gp.redo.add(seat)
                    continue
                add('move', cid=ncid, cli=cli)
                if bcid in dead:
                    left_dead.add(bcid)
                gp.stat('log:moved', '%s -> %s (%s)' % (cps[0].title, v['names'].get(ngid), seat))
            elif not ngid and bgid and conf and not all_gone and bgid not in deleted:
                sid = next(r.sid for r in cps if ba.get(r.sid) == bgid)
                if disp.get('assign', {}).get(sid, 0) is None:
                    continue
                add('ungroup', cli=cli)
                if bcid in dead:
                    left_dead.add(bcid)
                gp.stat('log:ungrouped', '%s (%s)' % (cps[0].title, seat))
        # 4. group order: the RELATIVE order of groups both lists know (a created group's default placement renumbers the others and is not an edit)
        cur_o = [gm[g] for g in v['order'] if g in gm]
        common = [g for g in v['order'] if g in bg and bg[g].get('pos') is not None and g not in disp_groups and g not in tgids]          # relative order of the groups NO delivered op touched
        bcommon = [g for g in sorted((g for g in bg if bg[g].get('pos') is not None), key=lambda g: bg[g]['pos']) if g in set(common)]
        seeded = any(o['op'] == 'order' and o['org'] == org for o in gs['ops'])
        if conf and common != bcommon and disp.get('order') != common:
            add('order', order=cur_o)
            gp.stat('log:reordered', 'groups of workspace %s (%s)' % (org, seat))
        elif not seeded and len(cur_o) >= 2:
            add('order', order=cur_o)                      # the FIRST read of a workspace with two or more groups seeds the group order once, whatever the baseline says (groups a delivery creates then get a place)
            lines.append('groups of %s in workspace %s: the initial group order was logged (the first read of a workspace seeds it once)' % (seat, org))
            if add_line is not None:
                lines[add_line] = lines[add_line].replace('new groups and memberships only', 'new groups and memberships, and the initial group order')
        # 5. the leaving seat wins: editing a dead cid revives it, with that seat's name and every member it holds now (but see stays_out)
        for cid in sorted({o['cid'] for o in new_ops if o['op'] in ('rename', 'move') and o['cid'] in dead} | left_dead):
            top_m = newest_by_key(gs['ops'])
            gid = next((g for g, c in gm.items() if c == cid and g in v['names']), None)
            if gid is None or gid not in v['names']:
                continue
            dead.remove(cid)
            gd.pop(gid, None)                                      # a kept group its own seat revives is no longer one a delete is waiting on
            names[cid] = v['names'][gid]
            add('create', cid=cid, name=v['names'][gid])
            for cli in sorted(view.by_cli):                        # every member (but see stays_out), also one whose move is already logged above: a move before the create finds no group on a seat that took the delete
                cps = copies_in(view, cli, org)
                if cps and held_gid(cps, wba, v['assign']) == gid and not stays_out(top_m, seat, org, cli, cps, wba, v['assign'], gid):
                    add('move', cid=cid, cli=cli)
            gp.stat('log:revived', '%s (%s won over a deletion elsewhere)' % (v['names'][gid], seat))
    return gs['head'] - n0


def g_target_unknown(gs, target, acct, df, tview, dep, gp):
    """The target stash's groups and memberships the log lacks become create / move ops from the target (identity rule above), so they reach other seats and never return.
    A move into a deleted group counts as lacking for a membership in a group first read here."""
    n0 = gs['head']
    for scope in sorted(group_snapshot(df.obj, acct)):
        org = scope_org(scope)
        v = gview(df.obj, scope)
        if v is None:
            continue
        gm = gs['gids'].setdefault(org, {}).setdefault(target, {})
        first = {gid for gid, _ in v['groups'] if gid not in gm}            # groups read here for the first time: who is in them was decided on this seat, not left over from an older delivery
        for gid, name in v['groups']:
            if gid not in gm:
                cid, is_new = g_identity(gs, org, target, gid, name)
                if is_new:
                    g_add(gs, org, 'create', target, dep, cid=cid, name=name)
                    gp.stat('elsewhere', 'group %s already on %s, not yet synced' % (name, target))
        keys = {k: o for k, o in newest_by_key(gs['ops']).items() if k[0] == 'm' and k[1] == org}
        dead = set(gs['dead'].get(org, []))
        for cli in sorted(tview.by_cli):
            cps = copies_in(tview, cli, org)
            gid = pref_gid(cps, v['assign']) if cps else None
            o = keys.get(('m', org, cli))
            if gid and gid in gm and (o is None or (gid in first and o['op'] == 'move' and o['cid'] in dead)):      # a move into a deleted group says nothing against a group first read here
                g_add(gs, org, 'move', target, dep, cid=gm[gid], cli=cli)
        cur_o = [gm[g] for g in v['order'] if g in gm]
        if len(cur_o) >= 2 and not any(o['op'] == 'order' and o['org'] == org for o in gs['ops']):
            g_add(gs, org, 'order', target, dep, order=cur_o)          # the one-time order seed (also in g_departure): the first read of a workspace with two or more groups
    return gs['head'] - n0


# ---- projection onto the target ---------------------------------------------------------------------------------------------------

def _find_group(groups, gid):
    return next((g for g in groups if g.get('id') == gid), None)


def _drop_key(order, key):
    for gid in list(order):
        if isinstance(order[gid], list) and key in order[gid]:
            order[gid] = [k for k in order[gid] if k != key]
            if not order[gid]:
                del order[gid]


def _apply_order(secs, groups, rev, op_cids, created, names):
    """-> the new section list, or None when it would not change. Only the manual sections of groups move: every other section keeps its place; the groups the op does not list
    stay after their nearest listed predecessor; a group created in this delivery gets a manual section (settings copied from a neighbouring manual section) at its op position."""
    gid_set = {g['id'] for g in groups}
    full = [s for _, _, s in sorted((((x.get('order') if isinstance(x.get('order'), (int, float)) else 0), i, x) for i, x in enumerate(secs)), key=lambda t: (t[0], t[1]))]

    def is_g(x):
        return x.get('kind') == 'manual' and x.get('id') in gid_set
    cur = [x['id'] for x in full if is_g(x)]
    sec = {x['id']: x for x in full if is_g(x)}
    listed = [rev[c] for c in op_cids if c in rev and rev[c] in gid_set and (rev[c] in sec or rev[c] in created)]
    res = list(listed)
    for i, g in enumerate(cur):
        if g not in res:
            pred = next((p for p in reversed(cur[:i]) if p in res), None)
            res.insert(0 if pred is None else res.index(pred) + 1, g)
    keep = []
    for i, g in enumerate(res):
        if g not in sec:
            nb = sec.get(res[i - 1]) if i else None
            nb = nb or next((sec[x] for x in res[i + 1:] if x in sec), None)
            if nb is None:
                continue                                          # no neighbouring manual section to copy settings from: the group lands at the app's default spot
            new = {**nb, 'id': g, 'name': names.get(g, '')}
            if 'members' in nb:
                new['members'] = []
            sec[g] = new
        keep.append(g)
    slots = [i for i, x in enumerate(full) if is_g(x)]
    if not slots:
        return None
    out, ri = [], 0
    for i, x in enumerate(full):
        if i in slots:
            if ri < len(keep):
                out.append(sec[keep[ri]])
                ri += 1
            if i == slots[-1]:
                out += [sec[g] for g in keep[ri:]]
                ri = len(keep)
        else:
            out.append(x)
    out = [x if x.get('order') == i else {**x, 'order': i} for i, x in enumerate(out)]
    if [(x.get('id'), x.get('order')) for x in out] == [(x.get('id'), x.get('order')) for x in secs] and len(out) == len(secs):
        return None
    return out


def _owns_group_members(held, order, secs, gid, view, org):
    """Deleting a group also drops its order and manual section. Protect keys present only there too."""
    refs = [held, order.get(gid, [])]
    refs.extend(x.get('members', []) for x in (secs or []) if x.get('id') == gid)
    for keys in refs:
        if not isinstance(keys, list):
            return False
        for key in keys:
            if not isinstance(key, str) or not key.startswith('code:local_'):
                return False
            rec = view.recs.get(key[len('code:'):])
            if not rec or rec.org.casefold() != org.casefold():
                return False
    return True


def g_project(gs, target, scope, obj, tview, ops, gp, gen='', installed=()):
    """Apply the deliverable `ops` to a copy of the target's store `obj`, in `scope`. -> (new obj, touched, delivered seqs, deferred seqs, changed). Keys the sync does not own
    (code:session_*, project:*, a code:local_ key with no record on the target) are never touched; section settings never change."""
    new = copy.deepcopy(obj)
    st = new['state']
    org = scope_org(scope)
    sc = st['customGroupsByScope'][scope]
    groups = sc['groups']
    for kk in ('assignments', 'order'):
        if sc.get(kk) is None:
            sc[kk] = {}
        elif not isinstance(sc[kk], dict):
            raise ValueError('unknown group %s shape' % kk)
    asg, order = sc['assignments'], sc['order']
    cs = (st.get('codeSidebarByScope') or {}).get(scope)
    secs = cs['sections'] if isinstance(cs, dict) and isinstance(cs.get('sections'), list) else None
    gm = gs['gids'].setdefault(org, {}).setdefault(target, {})
    live_gids = {g.get('id') for g in groups}
    rev = {}
    for g_, c_ in gm.items():                                              # a deleted group's gid stays mapped (below): the cid points at the gid that is still a group
        if c_ not in rev or g_ in live_gids:
            rev[c_] = g_
    gdel = gs['gdel'].setdefault(org, {}).setdefault(target, {})
    names = gs['names'].setdefault(org, {})
    touched = {'gids': [], 'sids': [], 'order': False}
    delivered, deferred, created = [], [], []
    changed = False
    sec_changed = False
    mode = next((g.get('mode') for g in groups if g.get('mode')), 'code')
    for o in ops:
        k, cid = o['op'], o.get('cid')
        gid = rev.get(cid) if cid else None
        grp = _find_group(groups, gid) if gid else None
        if k == 'create':
            if grp:
                delivered.append(o['seq'])
                continue
            name = names.get(cid) or o.get('name') or ''
            if not gid or gid in gdel:                                    # a gid mapped and unused is reused (a second stage is idempotent); one whose group was deleted here gets a fresh id
                for g0 in [g0 for g0, c0 in gm.items() if c0 == cid]:
                    gm.pop(g0)
                    gdel.pop(g0, None)
                gid = 'cg-' + str(uuid.uuid4())
            gm[gid] = cid
            rev[cid] = gid
            groups.append({'id': gid, 'name': name, 'mode': mode})
            created.append(gid)
            touched['gids'].append(gid)
            gp.stat('created', '%s (from %s)' % (name, o['from_seat']))
            changed = True
        elif k == 'rename':
            name = names.get(cid) or o.get('name') or ''
            if grp and grp.get('name') != name:
                if any(g2 is not grp and g2.get('name', '').casefold() == name.casefold() for g2 in groups):
                    gp.stat('skipped', 'rename of %s to %s: another group there already has that name; there are now two groups of that name' % (grp.get('name'), name))
                gp.stat('renamed', '%s -> %s (from %s)' % (grp.get('name'), name, o['from_seat']))
                grp['name'] = name
                touched['gids'].append(gid)
                changed = True
                for x in (secs or []):                                         # the app keeps a group's manual section named like the group (every real store does): the section is renamed too, and the list is staged
                    if isinstance(x, dict) and x.get('id') == gid and x.get('kind') == 'manual' and x.get('name') != name:
                        x['name'] = name
                        sec_changed = True
        elif k in ('move', 'ungroup'):
            cps = copies_in(tview, o['cli'], org)
            if not cps:
                if k == 'move':
                    deferred.append(o['seq'])
                    gp.stat('deferred', 'no copy of "%s" on %s yet (its group comes at a later switch)' % (o['cli'], target))
                elif cid:
                    deferred.append(o['seq'])                                  # a move into a deleted group: it waits too, and is a move again if the group is back on this seat by the time the session gets here
                delivered.append(o['seq'])
                continue
            if k == 'move':
                if not grp:
                    gp.stat('skipped', 'move of %s: its group is not on %s' % (cps[0].title, target))
                else:
                    key = 'code:' + cps[0].sid
                    if asg.get(key) != gid:
                        asg[key] = gid
                        _drop_key(order, key)
                        order.setdefault(gid, []).append(key)
                        touched['sids'].append(cps[0].sid)
                        gp.stat('moved', '%s -> %s (from %s)' % (cps[0].title, grp.get('name'), o['from_seat']))
                        changed = True
            else:
                for r in cps:
                    key = 'code:' + r.sid
                    if key in asg and not (grp and asg[key] == gid):             # a session already in the deleted group (`cid`) goes with that group's delete, or stays with it when it is kept
                        del asg[key]
                        _drop_key(order, key)
                        touched['sids'].append(r.sid)
                        gp.stat('ungrouped', ('%s (%s moved it to a group that was then deleted)' if cid else '%s (from %s)') % (r.title, o['from_seat']))
                        changed = True
        elif k == 'delete':
            if grp and gid in gdel and gdel[gid].get('cid') == cid and gdel[gid].get('gen') in installed:
                # this delete was delivered before and that staged pair WAS installed, yet the group is still here (the app kept it, or the check never saw it): never a second destructive op
                gp.stat('disputed', 'group %s on %s was delivered for deletion and is still there (the app kept it, or the check did not see it); not deleted again' % (grp.get('name'), target))
            elif grp:
                held = [kk for kk, vv in asg.items() if vv == gid]
                if not _owns_group_members(held, order, secs, gid, tview, org):
                    gp.stat('kept', 'group %s on %s holds sessions this sync does not own: not deleted' % (grp.get('name'), target))
                else:
                    for kk in held:
                        del asg[kk]
                        touched['sids'].append(kk[len('code:'):])
                    order.pop(gid, None)
                    groups.remove(grp)
                    if secs is not None and any(x.get('id') == gid for x in secs):
                        secs[:] = [x for x in secs if x.get('id') != gid]
                        sec_changed = True
                    gdel[gid] = {'cid': cid, 'name': grp.get('name'), 'members': sorted(kk[len('code:'):] for kk in held), 'gen': gen}      # the gid stays mapped to its cid; name and members as delivered (replaced by the launch state verify observes), to recognise a later user edit
                    touched['gids'].append(gid)
                    gp.stat('deleted', '%s (from %s)' % (grp.get('name'), o['from_seat']))
                    changed = True
        elif k == 'order':
            if secs is None:
                gp.stat('skipped', 'the group order: %s has no section list for this workspace' % target)
            else:
                ns = _apply_order(secs, groups, rev, o.get('order') or [], set(created), names_by_gid(groups))
                if ns is not None:
                    cs['sections'] = secs = ns
                    sec_changed = True
                    touched['order'] = True
                    gp.stat('reordered', 'groups of workspace %s (from %s)' % (org, o['from_seat']))
        delivered.append(o['seq'])
    changed = changed or sec_changed
    return new, touched, delivered, deferred, changed


def names_by_gid(groups):
    return {g['id']: g.get('name', '') for g in groups}


# ---- the target: unknown groups, delivery, staged store, baseline -----------------------------------------------------------------------

def g_fields(obj, acct, gscope=None, touched=None):
    """The group fields of a baseline for the store `obj` (the target's installed store)."""
    snap = group_snapshot(obj, acct)
    return {'g': snap, 'gscope': gscope, 'gconf': {s: False for s in snap}, 'gconfirmed': False, 'gtouched': touched or {}, 'gdisp': {}}


def g_stage_target(gs, gp, target, acct, df, tview, gen, dep, installed=()):
    """The target's side of one stage (the working group state `gs` already holds every merged departure). Fills gp: the stash baseline, and, when there is something to
    deliver, the staged Local Storage puts (store + plain marker + three-way base), the baseline and groups-plan.json."""
    if not df.ok:
        gp.skips.append('groups on %s: %s' % (target, df.why))
        return
    if not df.clean:
        gp.skips.append('groups on %s: its store was torn while the app wrote; nothing imported or delivered, tried again at the next stage' % target)
        return
    g_target_unknown(gs, target, acct, df, tview, dep, gp)
    gp.stash_baseline = g_fields(df.obj, acct)
    scope = df.obj['state'].get('lastSidebarScopeKey')
    scopes = own_scopes(df.obj, acct)
    if scope not in scopes or gview(df.obj, scope) is None:
        gp.skips.append('groups on %s: it has no active workspace of its own account (lastSidebarScopeKey %r); nothing delivered' % (target, scope))
        return
    others = [s for s in scopes if s != scope and deliverable(gs, target, scope_org(s))]
    if others:
        gp.lines.append('groups for workspace(s) %s wait until %s is switched in with that workspace active' % (', '.join(scope_org(s) for s in others), target))
    org = scope_org(scope)
    ops = deliverable(gs, target, org)
    if not ops:
        return
    if df.marker or df.base:
        gp.skips.append('groups on %s: the app has its own upload pending on %s; left as it is' % (target, scope))
        return
    saved_gids, saved_gdel = copy.deepcopy(gs['gids']), copy.deepcopy(gs['gdel'])
    new, touched, delivered, deferred, changed = g_project(gs, target, scope, df.obj, tview, ops, gp, gen, installed)
    gp.plan_file = {'target': target, 'gen': gen, 'org': org, 'scope': scope, 'head': gs['head'], 'delivered': delivered, 'deferred_new': deferred, 'staged': False}
    if not changed:
        gs['gids'], gs['gdel'] = saved_gids, saved_gdel
        return
    base = jdump({'stamp': scope, 'replaced': [], 'base': wire_base(df.obj['state'], scope, sections=True)})
    units = wire_length(base)
    if units > BASE_LIMIT:
        gs['gids'], gs['gdel'] = saved_gids, saved_gdel
        gp.plan_file = None
        gp.skips.append('groups on %s: the three-way base is %d characters (over %d); the group part is skipped' % (target, units, BASE_LIMIT))
        return
    text = json.dumps(new, separators=(',', ':'), ensure_ascii=False)
    gp.puts = [(L.ls_key(DF_NAME), encode_like(df.raw, text)), (L.ls_key(PEND_MARK), L.ls_encode(scope)), (L.ls_key(PEND_BASE), L.ls_encode(base))] + mirror_put(df, new, acct)
    gp.projected = (scope, new)
    gp.baseline = g_fields(new, acct, scope, {scope: touched})
    gp.plan_file['staged'] = True
    gp.n = len([1 for k, v in gp.stats.items() if k in ('created', 'renamed', 'deleted', 'moved', 'ungrouped', 'reordered') for _ in v])
    gp.dirty = True


def g_report(gp):
    out = []
    for kind, label in (('log:created', 'groups logged as created'), ('log:renamed', 'groups logged as renamed'), ('log:deleted', 'groups logged as deleted'),
                        ('log:moved', 'moves logged'), ('log:ungrouped', 'un-groupings logged'), ('log:reordered', 'group order logged'),
                        ('log:revived', 'revived groups (the leaving seat won)'),
                        ('created', 'created groups'), ('renamed', 'renamed groups'), ('deleted', 'deleted groups'), ('moved', 'group moves'), ('ungrouped', 'un-grouped sessions'),
                        ('reordered', 'group order'), ('deferred', 'deferred (no copy yet)'), ('kept', 'kept'),
                        ('skipped', 'left alone'), ('elsewhere', 'picked up from elsewhere'), ('disputed', 'disputed (the app did not keep it)')):
        items = gp.stats.get(kind)
        if items:
            out.append('groups, %s: %d' % (label, len(items)))
            out += ['  ' + t for t in items]
    out += ['groups: ' + t for t in gp.lines]
    out += ['groups skipped: ' + t for t in gp.skips]
    return out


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


def part_timer(path):
    """-> done(part): appends to `path` how long the part that just ended took. Written part by part, so a stage that is killed leaves the times of the parts it finished
    (the part it was in is the one after the last line). Processor time far below elapsed time means the part was waiting: for the disk, a lock or a busy PC."""
    start = time.perf_counter()
    last = [start, time.process_time()]

    def add(line):
        try:
            with open(path, 'a', encoding='utf-8', newline='\n') as f:
                f.write(line + '\n')
        except OSError:
            pass                                 # a timing that cannot be written must not cost the pins

    def done(part):
        now = [time.perf_counter(), time.process_time()]
        add('%8.2f s  %8.2f s  %8.2f s  %s' % (now[0] - last[0], now[1] - last[1], now[0] - start, part))
        last[:] = now
    add('stage started %s, after %.2f s of processor time to load\n   elapsed   processor  since start  part' % (time.strftime('%Y-%m-%d %H:%M:%S %z'), last[1]))
    return done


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


def gather(seats_root, app_dir, seats, target, state, markers, leaving='', known=None, extra=None, dfs=None, gstate=None, index=None, done=lambda part: None):
    """views and stash pins, read only for the seats the decision needs: the target, every seat with a marker not yet merged, and (records only, for the report's
    titles) the leaving seat. `extra` = {seat: (ls_dir, idb_dir)} replaces a seat's stash dirs (dry run's live snapshot). `known` = {seat: Pins} already read by
    this stage (the target's, read first): not read again. `index` = the stage's RecordIndex, `done` = its part_timer."""
    merged = state['seats']
    pending = {s for s, m in markers.items() if merged.get(s, {}).get('dep') != m['dep'] or (gstate is not None and gstate['gdeps'].get(s) != m['dep'])}
    views, stash = {}, {}
    needed = [s for s in seats if s == target or s in pending or s in (extra or {})]
    for s, acct in seats.items():                # every seat's records before the other seats' pin databases (the target's were read first): records are indexed as they are read, so a stage that is cut off keeps them
        if s in needed or s == leaving:
            views[s] = read_view(app_dir, acct, index)
            done('chat records of %s: %d sessions, %s' % (s, len(views[s].recs), '%d records read from disk' % index.read if index else 'no index'))
    for s in needed:
        dirs = (extra or {}).get(s) or seat_dirs(os.path.join(seats_root, s))
        stash[s] = (known or {}).get(s) or read_pins(*dirs)
        if dfs is not None and s not in dfs:
            dfs[s] = read_df(dirs[0])
        done('pin databases of %s' % s)
    return views, stash


def new_config_bytes(app_dir, pins, obj=None, acct='', was=None):
    """`obj`: the group store that goes in with it (None: groups off), for the config's groups mirror; `was`: that store before a group delivery (None: nothing delivered). -> None when the config already matches, else (sha256 of the config read, new file bytes). Skip when the file's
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
    pruned = obj is not None and prune_mirror(prefs.get(CFG_GROUPS), obj, acct, was)
    if set(cur) == set(pins):
        if not pruned:
            return None
    else:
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
    if plan.g:
        out += g_report(plan.g)
    return '\n'.join(out) + '\n'


# ---- stage -------------------------------------------------------------------------------------------------------------------

def stage_databases(seats_root, target, gdir, new_list, old_list, tp=None, group_puts=None, guards=(None, None)):
    """Copy the target's two sidebar dirs into the gen dir and write the new pin list into the COPIES. Returns the manifest numbers; on any
    failure removes what it made and raises Skip."""
    guards = tuple(g and g.fork() for g in guards)                        # the pins-only retry copies the seat again, so it must not expect this attempt's append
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
        pins_changed = set(new_list) != set(old_list)
        ls_puts = []
        if pins_changed:                                                  # a groups-only stage leaves the pin stores as they are
            lj['value'] = list(new_list)
            lj['timestamp'] = ts
            ij = json.loads(L.idb_json(iv))
            ij['state']['starredIds'] = list(new_list)
            ij['updatedAt'] = ts
            new_iv = L.idb_replace(iv, json.dumps(ij, separators=(',', ':'), ensure_ascii=True))      # IndexedDB values are one-byte V8 strings: escape anything non-ASCII (the reader decodes \u escapes)
            ls_puts.append((L.ls_key(LS_PIN_NAME), L.ls_encode(jdump(lj))))
        ls_puts += list(group_puts or [])                                 # ONE batch: pins, the group store, the plain pending marker and the three-way base land together
        L.append_batch(ls_dir, ls_puts, guards[0])
        if pins_changed:
            L.append_batch(idb_dir, [(ik, new_iv)], guards[1])
        back = read_pins(ls_dir, idb_dir, guards)
        if not back.ok or back.pins != list(new_list):
            raise L.LdbError('the staged stores do not read back as written (%s)' % (back.why or 'differs'))
        if group_puts:
            rd = read_df(ls_dir, guards[0])
            want = {k: v for k, v in group_puts}
            if not rd.ok or rd.raw != want[L.ls_key(DF_NAME)] or rd.marker != L.ls_decode(want[L.ls_key(PEND_MARK)]) or rd.base != L.ls_decode(want[L.ls_key(PEND_BASE)]):
                raise L.LdbError('the staged group store does not read back as written (%s)' % (rd.why or 'differs'))
        return back.manifest
    except (L.LdbError, OSError, ValueError, KeyError, TypeError) as e:
        for d in made:
            shutil.rmtree(d, ignore_errors=True)
        raise Skip('staging refused (%s)' % e)


def baseline_obj(gen, pins, manifest):
    """What was installed: the rotator adds `created` (the creation times of the live databases right after the install) and writes it once."""
    return {'gen': gen, 'pins': list(pins), 'manifest': manifest}


def prepare_config(app_dir, pins, gdir, name, pair, obj=None, acct='', was=None):
    """The shared config's outcome for a pin list and the group store `obj`: 'match', 'prepared' (<gen>\\<name> written, naming `pair`) or 'refused: <why>'. Any older file of that name goes."""
    path = os.path.join(gdir, name)
    try:
        os.unlink(path)
    except OSError:
        pass
    try:
        cfg = new_config_bytes(app_dir, pins, obj, acct, was)
    except Skip as e:
        return 'refused: %s' % e
    if cfg is None:
        return 'match'
    write_text(path, jdump({'sha256': cfg[0], 'pair': pair, 'b64': base64.b64encode(cfg[1]).decode('ascii')}))
    return 'prepared'


def mark_installed(seats_root, gs):
    """Records, in each `gdel` entry (any seat), that its generation's group upload WAS installed: that generation's groups-plan.json says `staged: true` AND its install.json shows the
    staged pair installed for that seat. The fact is kept in the entry (`inst`), so a generation folder the rotator prunes later never turns into a retry. -> True when gs changed."""
    changed = False
    for orgd in gs['gdel'].values():
        for seat, ents in (orgd.items() if isinstance(orgd, dict) else []):
            for e in (ents.values() if isinstance(ents, dict) else []):
                gen = e.get('gen') if isinstance(e, dict) else None
                if not isinstance(gen, str) or e.get('inst') or not SAFE_GEN.match(gen):
                    continue
                try:
                    gp = jread(os.path.join(seats_root, WORK, gen, GPLAN))
                    j = jread(os.path.join(seats_root, WORK, gen, INSTALL))
                except (OSError, ValueError):
                    continue
                if (isinstance(gp, dict) and gp.get('gen') == gen and gp.get('target') == seat and gp.get('staged') is True
                        and isinstance(j, dict) and j.get('gen') == gen and j.get('target') == seat and j.get('pair') == 'staged'):
                    e['inst'] = changed = True
    return changed


def installed_gens(gs, target):
    """The generations of the target's own delivered deletes (`gdel`) whose group upload was installed (`inst`): a delete delivered in one of them whose group is still there was not
    retried (the app kept it, or the check never saw it); only a delete that never went in is delivered again."""
    return {e['gen'] for org in gs['gdel'].values() for e in ((org.get(target) or {}).values() if isinstance(org, dict) else []) if isinstance(e, dict) and e.get('inst') and e.get('gen')}


def early_pending(gpath, gs0, seats, markers, stash, dfs, views):
    """Every departure the group state has not acknowledged and whose stash reads CLEANLY gets its group read saved in gpending[seat] NOW, before compute and before anything that
    can fail or be killed: a visit that follows an unacknowledged departure can lose the edit (the app loads the server copy over the stash). -> the group state to use; a write
    that fails raises Skip with the previous gpending untouched (the file is replaced atomically)."""
    gs1 = copy.deepcopy(gs0)
    changed = False
    for s, m in markers.items():
        sp, df = stash.get(s), dfs.get(s)
        if gs1['gdeps'].get(s) == m['dep'] or m.get('dismissed') is True or not isinstance(m.get('baseline'), dict):
            continue
        if sp is None or not sp.ok or check_marker(m, sp) or df is None or not df.ok or not df.clean:
            continue
        changed = save_pending(gs1, s, seats[s], m, df, views[s]) or changed
    if not changed:
        return gs0
    write_gstate(gpath, gs1)
    return gs1


def run_stage(a):
    seats_root, app_dir, gen = a.seats, a.app, a.gen
    gdir = os.path.join(seats_root, WORK, gen)
    os.makedirs(gdir, exist_ok=True)
    if os.path.exists(os.path.join(gdir, 'result.json')):          # a generation is used by one stage only (the rotator allocates it unique)
        sys.stderr.write('sidebar-sync: generation %s already has a result\n' % gen)
        return 1
    done = part_timer(os.path.join(gdir, TIMINGS))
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
        ls_keys = {L.ls_key(n) for n in (LS_PIN_NAME, DF_NAME, PEND_MARK, PEND_BASE, LS_GROUPS)}      # every Local Storage key the stage reads or writes
        guards = (L.StageGuard(ls_keys.__contains__), L.StageGuard(L.is_idb_pin_key))
        tp = read_pins(*seat_dirs(os.path.join(seats_root, a.target)), guards=guards)
        bs = os.path.join(gdir, 'baseline-stash.json')
        tdf = read_df(seat_dirs(os.path.join(seats_root, a.target))[0], guards[0]) if a.groups else None
        gfields, gerr0 = None, ''
        if tdf is not None and tdf.ok:
            try:
                gfields = g_fields(tdf.obj, seats[a.target])             # the stash pair's group baseline: the stash as it is, unconfirmed (read additively until the app has loaded)
                jdump(gfields).encode('utf-8')
            except Exception as e:                                       # a store the group code cannot serialize: no group part in this stage, the pins go on
                gfields, gerr0 = None, '%s: %s' % (type(e).__name__, e)
        if tp.ok:
            bobj = baseline_obj(gen, tp.pins, tp.manifest)
            if gfields is not None:
                bobj.update(gfields)
            write_text(bs, jdump(bobj))
        else:
            try:
                os.unlink(bs)
            except OSError:
                pass
        gobj = tdf.obj if gfields is not None and tdf.clean else None      # a torn read is no evidence that a membership is gone
        stash_cfg = (prepare_config(app_dir, tp.pins, gdir, 'config-stash.json', 'stash', gobj, seats[a.target]) if tp.ok else 'refused: the target seat was not read', 'stash')
        config_outcome, config_pair = stash_cfg
        # marker_ok: the target's own departure marker reads cleanly against the stash that a stash install puts in. Only then may the rotator continue that
        # seat's baseline lineage instead of using baseline-stash.json (a marker whose manifests are newer than the stash's belongs to other databases).
        marker_ok = False
        mp = os.path.join(seats_root, a.target, DEPARTURE)
        if tp.ok and os.path.exists(mp):
            marker_ok = check_marker(load_marker(mp), tp) is None
        write_text(os.path.join(gdir, 'stash-result.json'), jdump({'target': a.target, 'gen': gen, 'config': stash_cfg[0], 'config_pair': 'stash', 'marker_ok': marker_ok}))
        done('pin databases of %s, its baseline and config' % a.target)
        with Lock(os.path.join(seats_root, SYNC_LOCK)), HistLock(os.path.join(seats_root, HIST_LOCK)):
            done('waiting for the sync and history locks')
            spath = os.path.join(seats_root, STATE)
            state = load_state(spath)
            markers = load_markers(seats_root, seats)
            gpath, gs0, gskip = os.path.join(seats_root, GSTATE), None, ''
            if a.groups:
                try:
                    gs0 = load_gstate(gpath)
                    if mark_installed(seats_root, gs0):
                        write_gstate(gpath, gs0)                        # the fact "installed" is kept in the gdel entry (a pruned generation folder never turns into a retry)
                except Skip as e:
                    gskip, gs0 = str(e), None                           # only the group part is skipped; pins stage as before
            # a target store the group code cannot serialize: the group part of the stage is skipped (pins stage as before), but the LEAVING seat's read is still saved first, so that
            # only the target's group delivery is dropped. shortcut: one such seat turns the group part off for every stage to it until its store is fixed (reported, not fixed).
            gdrop = bool(a.groups and gerr0)
            if gdrop:
                gskip = 'a group error (%s)' % gerr0
            dfs = {a.target: Df(False, 'its store cannot be saved') if gdrop else tdf} if gs0 is not None and tdf is not None else None
            index = RecordIndex(os.path.join(seats_root, RECORD_INDEX), set(seats.values()))
            done('sync state, departure markers and record index')
            views, stash = gather(seats_root, app_dir, seats, a.target, state, markers, leaving=a.leaving, known={a.target: tp}, dfs=dfs, gstate=gs0, index=index, done=done)
            if gs0 is not None:
                try:
                    gs0 = early_pending(gpath, gs0, seats, markers, stash, dfs, views)      # the FIRST durable group write, before anything that can fail
                except Exception as e:                                           # a Skip (the write failed) or any other error: the group half is skipped, the previous gpending is untouched
                    gskip, gs0 = '%s; the departure stays unacknowledged' % (e if isinstance(e, Skip) else '%s: %s' % (type(e).__name__, e)), None
            if gdrop:
                gs0 = None
            plan = compute(seats, views, state, markers, stash, a.target, gen, g={'gs': gs0, 'dfs': dfs, 'installed': installed_gens(gs0, a.target)} if gs0 is not None else None)
            if gskip:
                plan.lines.append('groups skipped: ' + gskip)
            if a.leaving and a.leaving not in seats:
                # the leaving seat is not a seat with a readable owner-uuid.txt, so its departure marker was never loaded: say so instead of ignoring its edits
                why_ = {'empty': 'its owner-uuid.txt is empty', 'unreadable': 'its owner-uuid.txt cannot be read'}.get(owner_file_state(seats_root, a.leaving), 'it has no owner-uuid.txt')
                plan.not_synced_seats.append(a.leaving)
                glost_ = plan.g is not None and not plan.g.error
                if glost_:
                    plan.g.redo.add(a.leaving)
                plan.not_synced.append('edits made on %s were not synced: %s; redo them%s' % (a.leaving, why_, '; group edits: ' + GREDO + gredo_if(a.leaving) if glost_ else ''))
            gp = plan.g
            if gp is not None and gp.dirty:
                try:
                    jdump(gp.state).encode('utf-8')                     # strict: a value contributed by the leaving seat or the target that cannot be saved degrades to pins only
                except (UnicodeError, ValueError, TypeError) as e:
                    gp.fail(e)
            # the decision is complete: write decision.json BEFORE the commit (atomic, like verify.txt), so a stage killed at the rotator's timeout or crashing anywhere from the commit on
            # still leaves the not-synced seats the commit is about to record as dismissed. A write that fails is said on stderr, never swallowed.
            try:
                dj = os.path.join(gdir, DECISION)
                write_text(dj + '.tmp', jdump(dict({'target': a.target, 'gen': gen, 'not_synced': sorted(set(plan.not_synced_seats)), 'dismissed': sorted(set(plan.dismissed_seats))},
                                                 **({'groups_redo': sorted(plan.g.redo)} if plan.g is not None and plan.g.redo else {}))))
                os.replace(dj + '.tmp', dj)
            except OSError as e:
                sys.stderr.write('sidebar-sync: could not write %s (%s); the not-synced seats are in result.json only\n' % (DECISION, e))
            if gp is not None and gp.dirty:
                write_gstate(gpath, gp.state)       # S25: the group state first; a failed write skips the stage BEFORE the pin commit, so nothing is half-committed
            write_state(spath, plan.state)          # THE COMMIT: the merged departures and what was read from the target; nothing here depends on the install
            done('working out the changes and saving the state')
            gputs = gp.puts if gp is not None else None
            n = len(plan.adds) + len(plan.removes) + (gp.n if gputs else 0)
            if plan.new_list is not None:
                changed = set(plan.new_list) != set(plan.old_list)
                if changed or gputs:
                    try:
                        try:
                            man = stage_databases(seats_root, a.target, gdir, plan.new_list, plan.old_list, tp, group_puts=gputs, guards=guards)
                        except Skip as e:
                            if not (gputs and changed):
                                raise
                            gp.skips.append('groups on %s: %s' % (a.target, e))                # S9/S21: a group failure skips only the group part; the pins stage as before
                            gp.puts = gp.baseline = gp.plan_file = gputs = None
                            n = len(plan.adds) + len(plan.removes)
                            man = stage_databases(seats_root, a.target, gdir, plan.new_list, plan.old_list, tp, guards=guards)
                        bobj = baseline_obj(gen, plan.new_list, man)
                        if gp is not None and (gp.baseline or gp.stash_baseline):
                            bobj.update(gp.baseline or gp.stash_baseline)
                        elif gfields is not None:
                            bobj.update(gfields)        # group half skipped, pins staged: the stash's groups go in as they are (unconfirmed), or the next departure re-asserts every membership
                        write_text(os.path.join(gdir, 'baseline.json'), jdump(bobj))
                        if gp is not None and gp.plan_file:
                            write_text(os.path.join(gdir, GPLAN), jdump(gp.plan_file))
                        config_outcome, config_pair = prepare_config(app_dir, plan.new_list, gdir, 'config.json', 'staged', gp.projected[1] if gputs else gobj, seats[a.target], gobj if gputs else None), 'staged'
                    except Skip as e:
                        plan.skips.append(str(e))
                        n = 0
                done('building the changed databases and the config')
                if config_outcome.startswith('refused'):
                    plan.lines.append(config_outcome)
            if plan.skips:
                res = {'status': 'skipped', 'n': 0, 'reason': plan.skips[0]}
            else:
                res = {'status': 'synced' if n else 'nothing', 'n': n, 'gn': gp.n if (gp is not None and gputs) else 0, 'reason': ''}
            gerr = (gp.error if gp is not None else '') or ('groups skipped: ' + gskip if gskip else '') or ('groups skipped: ' + '; '.join(gp.skips) if gp is not None and gp.skips else '')       # a skip the group half survived is a warning too, never a clean "nothing to sync"
            if gerr:
                res['gerror'] = gerr                               # the rotator's last line is a warning, not "synced N pins." (report.txt names it)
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
    if a.groups:
        # Pin status "synced" or "nothing" does not prove that the group half ran. A clean
        # no-op is complete; a skipped group stage is not, even if a later verify confirms the stash.
        gp = plan.g if plan else None
        res['groups_status'] = ('complete' if res['status'] in ('synced', 'nothing') and gp is not None
                                and not gp.skips and not res.get('gerror') else 'skipped')
    text = report_text(plan, a.target, a.leaving) if plan else ''
    write_text(os.path.join(gdir, 'report.txt'), text)
    # the rotator installs a staged pair only when this names ITS target, ITS generation and the pair that exists
    res.update({'config': config_outcome, 'config_pair': config_pair, 'not_synced': sorted(set(plan.not_synced_seats)) if plan else [],
                'dismissed': sorted(set(plan.dismissed_seats)) if plan else []})
    if plan is not None and plan.g is not None and plan.g.redo:          # groups on only; also when the target's group delivery was skipped (gerror): the departure is acknowledged all the same
        res['groups_redo'] = sorted(plan.g.redo)
    res.update({'target': a.target, 'gen': gen, 'pair': 'staged' if (os.path.isdir(os.path.join(gdir, LS_DIR[0])) and os.path.isdir(os.path.join(gdir, IDB_DIR[0]))
                                                                      and os.path.exists(os.path.join(gdir, 'baseline.json'))) else 'stash'})
    done('report')
    write_text(os.path.join(gdir, 'result.json'), jdump(res))
    print(summary_line(res, os.path.join(gdir, 'report.txt')))
    return 0


def summary_line(res, report):
    ns = res.get('not_synced') or []
    gr = [s for s in res.get('groups_redo') or [] if s not in ns]
    lost = (['edits on %s not synced' % ', '.join(ns)] if ns else []) + (['group edits on %s not synced' % ', '.join(gr)] if gr else [])
    tail = '; %s - see %s' % ('; '.join(lost), report) if lost else ''
    gtail = '; groups skipped (see %s)' % report if res.get('gerror') else ''
    if res['status'] == 'synced':
        gn = res.get('gn') or 0
        return 'Sidebar: synced %d pins%s%s%s' % (res['n'] - gn, ', %d group edits' % gn if gn else '', gtail, tail if tail else '.')
    if res['status'] == 'nothing':
        return 'Sidebar: nothing to sync%s%s' % (gtail, tail if tail else '.')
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
            gs0 = None
            if a.groups:
                try:
                    gs0 = load_gstate(os.path.join(a.seats, GSTATE))      # read only: a dry run commits nothing
                    mark_installed(a.seats, gs0)
                except Skip as e:
                    print('groups skipped: %s' % e)
            if snap_failed:             # no live snapshot of the leaving seat: its OLD marker belongs to a previous visit and must not be previewed as this departure
                markers.pop(leaving, None)
            if leaving in extra:        # the marker the rotator would write at this departure: the seat's baseline as it is now, the live creation times
                try:
                    base = jread(os.path.join(a.seats, leaving, BASELINE))
                except (OSError, ValueError):
                    base = None
                markers[leaving] = {'dep': 'dry-run', 'at': now_filetime(), 'baseline': base, 'created': live_created(a.app)}
                markers[leaving]['_pending_dropped'] = pending_dropped_for(load_pending_dropped(a.seats), leaving, markers[leaving])
            dfs = {} if gs0 is not None else None
            views, stash = gather(a.seats, a.app, seats, a.target, state, markers, leaving=leaving, extra=extra, dfs=dfs, gstate=gs0)
            plan = compute(seats, views, state, markers, stash, a.target, 'dry', g={'gs': gs0, 'dfs': dfs, 'installed': installed_gens(gs0, a.target)} if gs0 is not None else None)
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


def _own_keys(gs, seat):
    """The op keys of the ops this seat logged at its own last departure: an item the live store shows differently on a NO-OP entry is, if it is one of these, that edit
    never having reached the server (the server copy replaced the stash at launch), not an edit made elsewhere (H2)."""
    dep = gs['gdeps'].get(seat)
    return {k for o in gs['ops'] if o['from_seat'] == seat and dep and o.get('dep') == dep for k in op_keys(o)}


def pending_items(entries, acct):
    """{scope: {'gids': set, 'sids': set, 'order': bool, 'gval': {gid: name|None}, 'sval': {sid: gid|None}, 'oval': [gid]|None}}: what the saved departure reads (gpending) changed against
    the baseline fields they were taken with, and the SAVED value of each such key (the newest entry that changed it wins). A live value that differs from the saved one on such a
    key is a SERVER RESTORE of an edit this seat made and has not yet had acknowledged (S13); one equal to it is the app having kept the edit."""
    out = {}
    for e in entries:
        if not isinstance(e, dict) or not isinstance(e.get('store'), dict):
            continue
        for scope, now in group_snapshot(e['store'], acct).items():
            was = (e.get('base') or {}).get(scope) or {}
            bg, ba, ng, na = was.get('groups', {}), was.get('assign', {}), now['groups'], now['assign']
            o = out.setdefault(scope, {'gids': set(), 'sids': set(), 'order': False, 'gval': {}, 'sval': {}, 'oval': None})
            gch = {g for g in set(bg) | set(ng) if (bg.get(g) or {}).get('name') != (ng.get(g) or {}).get('name') or (g in bg) != (g in ng)}
            sch = {x for x in set(ba) | set(na) if ba.get(x) != na.get(x)}
            o['gids'] |= gch
            o['sids'] |= sch
            o['gval'].update({g: (ng.get(g) or {}).get('name') if g in ng else None for g in gch})
            o['sval'].update({x: na.get(x) for x in sch})
            common = [g for g in ng if g in bg and bg[g].get('pos') is not None and ng[g].get('pos') is not None]
            if sorted(common, key=lambda g: bg[g]['pos']) != sorted(common, key=lambda g: ng[g]['pos']):
                o['order'], o['oval'] = True, sorted((g for g in ng if ng[g].get('pos') is not None), key=lambda g: ng[g]['pos'])
    return out


def _same_rel_order(live, saved):
    """The groups both orders know are in the same relative order."""
    live, saved = live or [], saved or []
    return [g for g in live if g in set(saved)] == [g for g in saved if g in set(live)]


def pending_blocks(df, scope):
    """Does the live store's own pending upload (the app's marker, or the stamp of its base) concern `scope`? A marker or base that names no workspace (or cannot be read) blocks every one."""
    if df.marker is None and df.base is None:
        return False
    named = set()
    if df.marker is not None:
        named.add(df.marker.split('|', 1)[0])
    if df.base is not None:
        try:
            st = json.loads(df.base).get('stamp')
        except (ValueError, AttributeError):
            st = None
        if not isinstance(st, str):
            return True
        named.add(st.split('|', 1)[0])
    return scope in named or '' in named


def confirm_groups(a, seats, inst, df, b, gs, view):
    """The Confirmation of the plan, for the seat's baseline `b` against the LIVE store `df` (a clean read). -> (new gdisp, new gconf, lines, stats) where stats are
    {'disputed': [..], 'elsewhere': [..], 'redo': [..], 'lost': {scope: bool}} ('lost': for a workspace that could be judged, whether something a delivery put there is missing from a
    store that lost everything at once; a workspace left unjudged, its upload still pending, has no entry). Per scope: a difference on an item a delivered op touched is DISPUTED (the app did not keep it: reported, not re-sent,
    and at departure a value equal to it is not evidence); a difference on any other item is an edit made elsewhere (the baseline keeps the pre-sync value, so the departure
    turns it into ops); except one that undoes an op this seat logged at its own last departure (H2). A scope whose pending upload the app has not taken yet, or whose
    groups all vanished at once, stays unconfirmed."""
    acct = seats[a.target]
    lines, stats = [], {'disputed': [], 'elsewhere': [], 'redo': [], 'lost': {}}
    # A second read must earn its own confirmation. A missing workspace or a pending upload
    # cannot inherit "confirmed" from the first read, even when every other workspace is clean.
    gdisp, gconf, posfix = {}, dict.fromkeys(b.get('g') or {}, False), {}
    own = _own_keys(gs, a.target)
    pend = pending_items(gs['gpending'].get(a.target, []), acct)
    for scope, bs in (b.get('g') or {}).items():
        org = scope_org(scope)
        lv = gview(df.obj, scope) if scope in own_scopes(df.obj, acct) else None

        def missing(names, assign):
            """Is anything a delivered op put into this workspace absent from the live store? (An order op alone: every group it placed.)"""
            t = (b.get('gtouched') or {}).get(scope, {})
            tg_, ts_ = [g for g in t.get('gids', []) if g in bs.get('groups', {})], [s for s in t.get('sids', []) if s in bs.get('assign', {}) and s in view.recs]
            if t.get('order') and not tg_ and not ts_:
                return bool(bs.get('groups')) and all(g not in names for g in bs['groups'])
            return any(g not in names for g in tg_) or any(not assign.get(s) for s in ts_)
        pending = (scope == b.get('gscope') and (df.marker is not None or df.base is not None)) or pending_blocks(df, scope)
        if lv is None:
            lines.append('groups: workspace %s is not in the live store yet; not confirmed' % org)
            if not pending:
                stats['lost'][scope] = missing({}, {})
            continue
        if pending:          # the install's own workspace, or any workspace the app's pending marker / base names (a stash or pins-only pair has no gscope)
            lines.append('groups: the app has not taken the pending upload of workspace %s yet (marker or base still set); not confirmed' % org)
            continue
        tch = (b.get('gtouched') or {}).get(scope, {})
        tgd, tsd = set(tch.get('gids', [])), set(tch.get('sids', []))          # touched by a DELIVERED op
        pv = pend.get(scope) or {'gids': set(), 'sids': set(), 'order': False, 'gval': {}, 'sval': {}, 'oval': None}
        tg, ts = tgd | pv['gids'], tsd | pv['sids']
        bg, ba = bs.get('groups', {}), bs.get('assign', {})
        untouched = [g for g in bg if g not in tg]
        if (bg and all(g not in lv['names'] for g in bg)) or (untouched and all(g not in lv['names'] for g in untouched)):
            lines.append('groups: every group of workspace %s is gone from the live store at once; no evidence, not confirmed' % org)
            stats['lost'][scope] = missing(lv['names'], lv['assign'])
            continue
        if all_assign_gone(ba, ts, lv['assign'], view.recs):
            lines.append('groups: every group assignment of workspace %s is gone from the live store at once; no evidence, not confirmed' % org)
            stats['lost'][scope] = missing(lv['names'], lv['assign'])
            continue
        gm = gs['gids'].get(org, {}).get(a.target, {})
        seen_names = {}
        for _g, _n in lv['groups']:
            seen_names.setdefault(_n.casefold(), []).append(_n)
        for _k, _v in seen_names.items():
            if len(_v) > 1:
                lines.append('groups: workspace %s has %d groups named %r (made by hand elsewhere); they are separate groups' % (org, len(_v), _v[0]))
        disp = {'names': {}, 'assign': {}, 'groups': [], 'dropped': [], 'order': None}

        seen = {'g': set(), 's': set(), 'o': False}                  # the items the loops below found different from the baseline

        def verdict(item_keys, touched, text, kept=False):
            """'disputed' | 'redo' | 'elsewhere'. kept: the live value equals the one this seat's saved (unacknowledged) read holds: the app kept the edit, nothing to report"""
            if touched:
                if not kept:
                    stats['disputed'].append(text)
                return 'disputed'
            if any(k in own for k in item_keys):
                stats['redo'].append(text)
                return 'redo'
            stats['elsewhere'].append(text)
            return 'elsewhere'
        for gid, info in bg.items():
            cid = gm.get(gid)
            if gid not in lv['names']:
                seen['g'].add(gid)
                v = verdict([('x', org, cid)], gid in tg, 'group %s is missing from the live store' % info.get('name'), gid not in tgd and gid in pv['gval'] and pv['gval'][gid] is None)
                if v != 'elsewhere':
                    disp['dropped'].append(gid)
            elif lv['names'][gid] != info.get('name'):
                seen['g'].add(gid)
                v = verdict([('n', org, cid)], gid in tg, 'group %s is %s in the live store' % (info.get('name'), lv['names'][gid]), gid not in tgd and gid in pv['gval'] and pv['gval'][gid] == lv['names'][gid])
                if v != 'elsewhere':
                    disp['names'][gid] = lv['names'][gid]
        for gid, name in lv['groups']:
            if gid not in bg:
                seen['g'].add(gid)
                v = verdict([('x', org, gm.get(gid))], gid in tg, 'group %s is in the live store' % name, gid not in tgd and gid in pv['gval'] and pv['gval'][gid] == name)
                if v != 'elsewhere':
                    disp['groups'].append(gid)
        for r in view.recs.values():
            if r.org.casefold() != org.casefold():
                continue
            was, now = ba.get(r.sid), lv['assign'].get(r.sid)
            if was != now:
                seen['s'].add(r.sid)
                v = verdict([('m', org, r.cli)], r.sid in ts, 'session %s is %s in the live store' % (r.title, 'in group ' + str(lv['names'].get(now)) if now else 'ungrouped'),
                            r.sid not in tsd and r.sid in pv['sval'] and pv['sval'][r.sid] == now)
                if v != 'elsewhere':
                    disp['assign'][r.sid] = now
        common = [g for g in lv['order'] if g in bg and bg[g].get('pos') is not None and g not in tg]          # the relative order of the groups no delivered op touched (plan v8): a group a delivered op moved or placed does not make a reorder of the others "disputed"
        bcommon = [g for g in sorted((g for g in bg if bg[g].get('pos') is not None), key=lambda g: bg[g]['pos']) if g in set(common)]
        if common != bcommon:
            seen['o'] = True
            v = verdict([('o', org)], bool(tch.get('order')) or pv['order'], 'the group order of workspace %s differs in the live store' % org, not tch.get('order') and pv['order'] and _same_rel_order(lv['order'], pv['oval']))
            if v != 'elsewhere':
                disp['order'] = common
        elif any(bg[g].get('pos') is None for g in lv['order'] if g in bg):
            # no difference in the order the baseline knows, and the app has since given a group without a section its default place: from now on that place is the group's
            # position, so a later reorder of it is an edit (H5 only exempts the placement itself)
            posfix[scope] = {g: i for i, g in enumerate(g for g in lv['order'] if g in bg)}
        # a key this seat's saved read changed that the live store shows as the BASELINE has it (so the loops above saw no difference) is the server's restore of that edit: disputed
        # (the ops are unchanged: the saved read is replayed at departure whatever the live store shows)
        for gid in sorted(pv['gids'] - tgd - seen['g']):
            gnow = lv['names'].get(gid)
            if gnow == pv['gval'].get(gid):
                continue                                           # the live store shows the saved edit itself (the baseline may already hold it: a stash baseline): the app kept it
            stats['disputed'].append('group %s: this seat\'s edit (%s) was replaced by the server\'s value in the live store' % (gnow or (bg.get(gid) or {}).get('name') or gid, 'removed' if pv['gval'].get(gid) is None else pv['gval'][gid]))
        for r in view.recs.values():
            if r.org.casefold() == org.casefold() and r.sid in pv['sids'] - tsd - seen['s'] and lv['assign'].get(r.sid) != pv['sval'].get(r.sid):
                stats['disputed'].append('session %s: this seat\'s edit (%s) was replaced by the server\'s value in the live store' % (r.title, 'in group ' + str(lv['names'].get(pv['sval'].get(r.sid))) if pv['sval'].get(r.sid) else 'ungrouped'))
        if pv['order'] and not tch.get('order') and not seen['o'] and not _same_rel_order(lv['order'], pv['oval']):
            stats['disputed'].append('the group order of workspace %s: this seat\'s edit was replaced by the server\'s value in the live store' % org)
        gdisp[scope] = disp
        gconf[scope] = True
        stats['lost'][scope] = False                                 # what is missing here is reported item by item
    return gdisp, gconf, posfix, lines, stats


def group_report_lines(stats):
    out = []
    for t in stats['disputed']:
        out.append('groups, disputed (the app did not keep it; not sent again): ' + t)
    for t in stats['redo']:
        out.append('groups, did not reach the server; redo it: ' + t)
    for t in stats['elsewhere']:
        out.append('groups, picked up from elsewhere (an edit made on the account elsewhere; it joins this seat\'s next departure): ' + t)
    return out


GSUPERSEDED = 'this install is no longer the live one'


def write_group_confirmation(a, seats, inst, gdisp, gconf, posfix):
    """The seat's baseline gains gdisp / gconf / gconfirmed (under the seat lock, only while this install is still the live one; an absent baseline is never created). -> None or why not."""
    try:
        with Lock(os.path.join(a.seats, '.seat-write.lock'), wait=NARROW_WAIT, why='a seat switch, capture or keep-alive holds the seat lock'):
            if not _still_installed(a, seats, inst):
                return GSUPERSEDED
            bp = os.path.join(a.seats, a.target, BASELINE)
            b = jread(bp)
            if not isinstance(b, dict) or not isinstance(b.get('g'), dict):
                return 'the baseline has no group part'
            b['gdisp'] = {**(b.get('gdisp') or {}), **gdisp}
            b['gconf'] = {**(b.get('gconf') or {}), **gconf}
            for scope, fix in posfix.items():
                for gid, pos in fix.items():
                    if gid in b['g'].get(scope, {}).get('groups', {}):
                        b['g'][scope]['groups'][gid]['pos'] = pos
            b['gconfirmed'] = bool(b['g']) and all(b['gconf'].get(s) is True for s in b['g'])
            write_text(bp + '.tmp', jdump(b))
            os.replace(bp + '.tmp', bp)
    except (Skip, OSError, ValueError) as e:
        return str(e)
    return None


def record_launch(gs, a, gp, df, acct):
    """The `gdel` entries of THIS generation (the staged pair is installed and the app has taken the upload, as the caller checked): `inst` is recorded, and the first clean read of the
    live store overwrites each entry's name and members with the LAUNCH state the app shows (a group the app kept, in whatever shape). The departure revives a kept group only on a
    difference from that."""
    org, scope = gp.get('org'), gp.get('scope')
    v = gview(df.obj, scope) if scope in own_scopes(df.obj, acct) else None
    for gid, e in ((gs['gdel'].get(org) or {}).get(a.target) or {}).items():
        if not isinstance(e, dict) or e.get('gen') != a.gen:
            continue
        e['inst'] = True
        if v is not None and gid in v['names'] and not e.get('obs'):
            e['dmembers'] = e.get('members') or []                  # the members AS DELIVERED, for a later revive (members is overwritten with the launch state next)
            e['name'], e['members'], e['obs'] = v['names'][gid], sorted(sid for sid, g_ in v['assign'].items() if g_ == gid), True


def advance_cursor(a, inst, df, b, acct, seats):
    """The cursor moves to the log head recorded AT THE STAGE only when verify sees the marker and base consumed AND install.json shows the STAGED pair installed; the delivered
    seqs leave `deferred` (those with no copy yet stay). A stash-pair fallback moves neither. Under the seat lock and then the sync lock (the maintenance order), and only while this
    install is still the live one and the group state still exists: a --reset or --forget that landed meanwhile is never undone by the old cursor.
    -> (a line for verify.txt or '', whether the position could not be saved)."""
    try:
        gp = jread(os.path.join(a.seats, WORK, a.gen, GPLAN))
    except (OSError, ValueError):
        return '', False
    if not isinstance(gp, dict) or gp.get('gen') != a.gen or gp.get('target') != a.target:
        return '', False
    if inst.get('pair') != 'staged':
        return 'groups: the stash pair was installed; the log position did not move', False
    if gp.get('staged') and (df.marker is not None or df.base is not None):
        return 'groups: the pending upload was not taken yet; the log position did not move', False
    try:
        with Lock(os.path.join(a.seats, '.seat-write.lock'), wait=NARROW_WAIT, why='a seat switch, capture or keep-alive holds the seat lock'), Lock(os.path.join(a.seats, SYNC_LOCK), wait=20):
            path = os.path.join(a.seats, GSTATE)
            if not _still_installed(a, seats, inst) or not os.path.exists(path):
                return 'groups: this install is no longer the live one (or the group state was reset); the log position did not move', False
            gs = load_gstate(path)
            org = gp['org']
            cur = gs['cursor'].setdefault(a.target, {})
            cur[org] = max(cur.get(org, 0), gp['head'])
            dfr = gs['deferred'].setdefault(a.target, {})
            dfr[org] = sorted((set(dfr.get(org, [])) - set(gp.get('delivered', []))) | set(gp.get('deferred_new', [])))
            if gp.get('staged'):
                record_launch(gs, a, gp, df, acct)
            write_gstate(path, gs)
    except Skip as e:
        return 'groups: the log position could not be saved (%s)' % e, True
    return 'groups: the log position of %s in workspace %s is now %d' % (a.target, org, gp['head']), False


def group_check(a, seats, inst, recopy, cur, sleep):
    """The verify's group half: read the live store, confirm (twice: after the first settle and again ~3 minutes in), write the confirmation to the baseline, advance the cursor.
    -> (lines, differences, incomplete): `incomplete` lists what stopped the group check from being finished (a second read that failed, a confirmation or a log position that
    could not be saved, a delivery missing from a store that lost everything at once); a superseded install is not one of them."""
    lines, diffs, incomplete = [], 0, []
    lost = {}                              # workspace -> is a delivery missing there, by the last round that could judge it
    acct = seats[a.target]
    confirmed = None                       # the baseline's group scopes a first round confirmed (a later round that cannot read must take that back)
    read_failed = False                    # the LAST round could not read the live store: an unread look is not a clean one

    def failed_round(text, fail=True):
        """A round that could not be completed: its line replaces the earlier ones, and a confirmation an earlier round wrote is withdrawn."""
        nonlocal lines, read_failed, confirmed
        lines = [text]
        read_failed = fail
        if confirmed:
            why_ = write_group_confirmation(a, seats, inst, {}, dict.fromkeys(confirmed, False), {})
            lines[0] += '; the earlier confirmation was %s' % ('withdrawn' if why_ is None else 'NOT withdrawn (%s)' % why_)
            confirmed = None
            if why_ not in (None, GSUPERSEDED):
                incomplete.append('the earlier group confirmation could not be withdrawn')
    for rnd in range(2):
        incomplete.clear()                 # a write the last round completes is no longer missing
        if rnd:
            sleep(getattr(a, 'regroup', 0))
            recopy()
            gone = _supersession(a, seats, inst, sleep)
            if gone:
                raise Superseded(gone[1])
        df = None
        for attempt in range(3):
            if attempt:
                sleep(2)
                recopy()
                gone = _supersession(a, seats, inst, sleep)
                if gone:
                    raise Superseded(gone[1])
            df = read_df(cur['ls']) if cur['ls'] else None
            if df is not None and df.ok and df.clean:
                break
        if df is None or not df.ok or not df.clean:
            failed_round('groups: the live store could not be read cleanly (%s); not confirmed' % (df.why if df is not None and not df.ok else 'torn while the app wrote'))
            continue
        try:
            b = jread(os.path.join(a.seats, a.target, BASELINE))
            gs = load_gstate(os.path.join(a.seats, GSTATE))
        except (OSError, ValueError, Skip) as e:
            failed_round('groups: could not check (%s)' % e)
            continue
        if not isinstance(b.get('g'), dict):
            failed_round('groups: this install has no group baseline; nothing to confirm', False)
            continue
        read_failed = False
        gdisp, gconf, posfix, gl, stats = confirm_groups(a, seats, inst, df, b, gs, read_view(a.app, acct))
        why = write_group_confirmation(a, seats, inst, gdisp, gconf, posfix)
        if why is None:
            confirmed = list(b['g'])
        elif why != GSUPERSEDED:
            incomplete.append('the confirmation could not be saved')
        lost.update(stats['lost'])
        lines = gl + group_report_lines(stats) + ['groups: the baseline was not updated (%s)' % why if why else 'groups: confirmed %d of %d workspaces' % (sum(1 for v in gconf.values() if v), len(b['g']))]
        if not why:                        # a confirmation that was not written (superseded, or a write that failed) moves nothing
            cl, cfail = advance_cursor(a, inst, df, b, acct, seats)
            lines.append(cl)
            if cfail:
                incomplete.append('the log position could not be saved')
        diffs = len(stats['disputed']) + len(stats['redo'])
    if read_failed:
        incomplete.append('the group read failed')
    for scope in sorted(s for s, v in lost.items() if v):          # no evidence of an edit, but never a clean check either
        incomplete.append('something delivered to workspace %s is not in the live store' % scope_org(scope))
    return [x for x in lines if x], diffs, incomplete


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
        ginc = []
        if getattr(a, 'groups', False):
            try:
                gl, gd, ginc = group_check(a, seats, inst, recopy, cur, sleep)
            except Superseded as e:
                return done([str(e)])
            lines += gl
            diffs += gd
        if unread or ginc:        # a check that did not read every pin store, or could not finish its group half, is incomplete, never clean: differences=- (the next switch says "last check failed")
            parts = (['%d of the 3 stores (Local Storage, IndexedDB, config) could not be read (%d differences in what was read)' % (unread, diffs)] if unread else []) + \
                    (['the group check could not be completed (%s)' % '; '.join(ginc)] if ginc else [])
            return done(['incomplete: ' + '; '.join(parts)] + lines)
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
    deleted, advice = False, 'nothing was deleted; try again when any sync has finished'
    try:
        # the seat lock, then the sync lock (the maintenance order), and the group state must be readable, BEFORE anything is deleted: a refusal changes nothing
        with Lock(os.path.join(a.seats, '.seat-write.lock'), wait=0, why='a seat switch, capture or keep-alive holds the seat lock'), Lock(os.path.join(a.seats, SYNC_LOCK), wait=0):
            gpath = os.path.join(a.seats, GSTATE)
            advice = 'nothing was deleted; try once more, and if it says this again the file is damaged: --reset removes it, with the sync state of every seat'
            gs = load_gstate(gpath) if os.path.exists(gpath) else None          # the seat's group baseline goes with its baseline file; its log position goes here (the next entry is a bootstrap)
            deleted = True
            for f in (BASELINE, DEPARTURE):
                try:
                    os.unlink(os.path.join(d, f))
                except FileNotFoundError:
                    pass
            if gs is not None:
                for k in ('cursor', 'deferred', 'gdeps', 'gpending'):
                    gs[k].pop(a.forget, None)
                for org in list(gs['gids'].values()) + list(gs['gdel'].values()):
                    org.pop(a.forget, None)
                write_gstate(gpath, gs)
    except Skip as e:
        print('forget refused: %s; %s' % (e, 'the baseline and marker are already gone; run it again to finish the group state' if deleted else advice))
        return 1
    print('forgot the sidebar baseline and departure marker of seat %s (its next departure has nothing to compare and contributes nothing; its pins sync again after the next switch in)' % a.forget)
    return 0


def run_reset(a):
    '''--reset: every seat's baseline and departure marker go, then the state file and its .tmp LAST (a state file deleted alone replays every old marker). Under the
    seat lock (wait 0); every non-dot seat directory counts, not only those list_seats knows (a legacy seat captured without owner-uuid.txt gets no marker any more, but may still hold a baseline or marker from an earlier version).'''
    try:
        with Lock(os.path.join(a.seats, '.seat-write.lock'), wait=0, why='a seat switch, capture or keep-alive holds the seat lock'), Lock(os.path.join(a.seats, SYNC_LOCK), wait=0):
            for name in sorted(os.listdir(a.seats)):
                d = os.path.join(a.seats, name)
                if name.startswith('.') or not os.path.isdir(d):
                    continue
                for f in (BASELINE, DEPARTURE):
                    try:
                        os.unlink(os.path.join(d, f))
                    except FileNotFoundError:
                        pass
            for f in (RECORD_INDEX, RECORD_INDEX + '.tmp', STATE, STATE + '.tmp', GSTATE, GSTATE + '.tmp'):          # the group state last: a state deleted alone replays every old marker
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
    if a.journey == 'oplog':
        try:
            gs = load_gstate(os.path.join(a.seats, GSTATE))
        except Skip as e:
            print(e)
            return 1
        by = {}
        for o in gs['ops']:
            by[o['from_seat']] = by.get(o['from_seat'], 0) + 1
        print(json.dumps({'head': gs['head'], 'by_seat': by, 'ops': [{k: o.get(k) for k in ('seq', 'op', 'from_seat', 'name', 'cli', 'dep')} for o in gs['ops']]}))
        return 0
    tmp = tempfile.mkdtemp(prefix='sidebar-journey-')
    try:
        if a.journey == 'groups':
            # the LIVE app's groups for the workspace it shows: names, member session titles (for display) and ids (`member_cli`, the cross-seat CLI ids: a journey compares ids, never titles), section order (read from a snapshot copy, never the live files)
            live_u = live_account(a.app)
            seat = next((s for s, u in seats.items() if live_u and same_uuid(u, live_u)), '')
            ls, _ = snapshot_live_locked(a.seats, a.app, tmp)
            df = read_df(ls)
            if not seat or not df.ok:
                print(json.dumps({'seat': seat, 'error': df.why if not df.ok else 'the live login is no captured seat'}))
                return 0
            if not df.clean:                                 # a torn read is no evidence: the journey must not turn it into a passed row (S17)
                print('the live store is not clean (torn while the app wrote); try again')
                return 1
            scope = df.obj['state'].get('lastSidebarScopeKey')
            v = gview(df.obj, scope) if isinstance(scope, str) else None
            if v is None:
                print(json.dumps({'seat': seat, 'scope': scope, 'error': 'no group entry for the active workspace'}))
                return 0
            view = read_view(a.app, seats[seat])
            titles = {r.sid: r.title for r in view.recs.values()}
            members, member_cli = {}, {}
            for sid, gid in v['assign'].items():
                members.setdefault(gid, []).append(titles.get(sid, sid))
                member_cli.setdefault(gid, []).append(view.recs[sid].cli if sid in view.recs else sid)
            secs = {x.get('id'): x for x in (((df.obj['state'].get('codeSidebarByScope') or {}).get(scope) or {}).get('sections') or []) if isinstance(x, dict)}
            print(json.dumps({'seat': seat, 'scope': scope, 'marker': df.marker, 'base_pending': df.base is not None,
                              'groups': [{'name': n, 'members': sorted(members.get(g, [])), 'member_cli': sorted(member_cli.get(g, [])), 'pos': v['order'].index(g) if g in v['order'] else None,
                                          'section_name': (secs.get(g) or {}).get('name') if (secs.get(g) or {}).get('kind') == 'manual' else None,
                                          'collapsed': (secs.get(g) or {}).get('collapsed'), 'show': (secs.get(g) or {}).get('show')} for g, n in v['groups']]}))   # ASCII-only JSON: the console codepage cannot garble a Hebrew title
            return 0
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
    g.add_argument('--journey', choices=('pick', 'stores', 'groups', 'oplog'), help='read-only helpers for journey-sidebar-sync.ps1 and journey-sidebar-groups.ps1')
    p.add_argument('--leaving', default='')
    p.add_argument('--target', default='')
    p.add_argument('--gen', default='')
    p.add_argument('--root', help='sandbox root: seats in <root>\\seats, the app folder in <root>\\app')
    p.add_argument('--seats', help='seat root (default ~\\.claude-app-seats)')
    p.add_argument('--app', help='app data folder (default %%APPDATA%%\\Claude)')
    p.add_argument('--settle', type=int, default=75, help='verify: seconds after the app starts')
    p.add_argument('--wait', type=int, default=1800, help='verify: seconds to wait for the app to start')
    p.add_argument('--cli', default='')
    p.add_argument('--groups', action='store_true', help='also sync the sidebar GROUPS (machine-local rotator.local.json "sidebarGroups"); off = exactly the pin sync')
    p.add_argument('--regroup', type=int, default=105, help='verify: seconds after the first group check for the second read (the ~3 minute poll)')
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
