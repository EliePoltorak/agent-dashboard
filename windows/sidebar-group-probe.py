"""sidebar-group-probe.py: ONE guarded live experiment for agent-dashboard issue #10 (group sync). Not part of any switch.

Question: does the desktop app keep a sidebar group that was written into a seat's Local Storage while the app was closed,
when the app's own "pending upload" marker is set next to it? The app syncs `dframe-store` with the server
(/api/claude_code/organizations/<org>/user_settings, entry ccd/dframe-store). At launch the server copy wins unless
localStorage `ccd-sync-pending:ccd/dframe-store` equals `<account>/<org>`; with a `|migrate` ending the app merges the local
copy into the server copy and uploads it (read from the claude.ai bundle of 2026-12-12; unverified live).

  --prepare --seat F   seat F must NOT be the live seat. Under .seat-write.lock and .sidebar-sync.lock: copies F's stash Local Storage,
                       appends one batch to the COPY (dframe-store with one probe group holding one session, plus the marker),
                       re-reads it, moves the original aside to <seats>\\.sidebar-sync-backups\\probe-<stamp>\\ and puts the copy in its place.
                       Writes <seats>\\.sidebar-group-probe.json (what was done). Refuses when that file already exists.
  --check              reads the live profile (when the app is on the probe seat; a copy taken under the seat lock) or the seat's stash, and
                       reports: probe group present, its member, the marker, the pin list compared with before.
  --remove             second probe, after the seat ran with the first: under the same locks and checks, stages F's stash WITHOUT the probe group
                       (group, its assignments and order, its manual section) and the PLAIN marker `<acct>/<org>` (no `|migrate`): does the
                       app push a deletion? (`|migrate` merges by union, so it cannot.) Updates the record (phase, backup, staged_sha).
  --setup3             probe 3, step 1 (needs probe 2 staged and the seat not launched since): adds groups `zz3 A` (s1, s2), `zz3 B` (s3),
                       `zz3 C`, `zz3 D` to the staged store, keeping probe 2's plain marker, so the launch makes the server hold exactly
                       that store (OLD, kept in the record). The owner then, in the app on that visit: creates `zz3 N`, deletes `zz3 B`,
                       renames `zz3 C` to `zz3 C2` (newer server edits), and leaves the seat.
  --stage3             probe 3, step 2 (the seat ran since --setup3, holds no pending marker or base): stages OLD + the tool's edits (create `zz3 T`
                       with s2, rename `zz3 A` -> `zz3 A2`, delete `zz3 D`) with the PLAIN marker and the app's three-way base
                       `ccd-sync-pending-base:ccd/dframe-store` = {stamp, replaced: [], base: wire(OLD)}. Pass after a launch: A2(s1),
                       T(s2), C2, N present; B and D absent; s3 ungrouped; marker and base gone.
  --restore            only before the seat was ever launched (its stash still holds the copy this probe made, or none at all because the swap
                       was interrupted): puts the backup of the LAST probe step back and drops the probe record.

Stdlib only. Run as `py -3 -I sidebar-group-probe.py ...`. `--root <dir>` = sandbox (seats in <dir>\\seats, app in <dir>\\app).
"""
import argparse
import copy
import glob
import hashlib
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sidebar_ldb as L  # noqa: E402

_spec = importlib.util.spec_from_file_location('sidebar_sync', os.path.join(HERE, 'sidebar-sync.py'))
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)

PROBE_FILE = '.sidebar-group-probe.json'
GROUP_NAME = 'zz probe (delete me)'
STORE = 'dframe-store'
MARKER = 'ccd-sync-pending:ccd/' + STORE
PIN_KEY = 'LSS-persisted.starred-local-code-sessions'
BASE_KEY = 'ccd-sync-pending-base:ccd/' + STORE
Z3 = 'zz3 '
wire_base = S.wire_base          # moved into the sync module (PR 2); the probe's base has no sidebarSections, as in probe 3
encode_like = S.encode_like


def _session_records(app_dir, acct, org):
    """Unarchived local sessions, newest first. Break ties identically for both probes."""
    recs = []
    for p in glob.glob(os.path.join(app_dir, 'claude-code-sessions', acct, org, 'local_*.json')):
        try:
            j = S.jread(p)
        except (OSError, ValueError):
            continue
        if not isinstance(j, dict):
            continue
        sid = j.get('sessionId')
        if not isinstance(sid, str) or not sid.startswith('local_') or j.get('isArchived'):
            continue
        last = j.get('lastActivityAt')
        recs.append((last if isinstance(last, (int, float)) else 0, sid, str(j.get('title') or sid)))
    return sorted(recs, key=lambda rec: rec[:2], reverse=True)


def pick_sessions(app_dir, acct, org, n, grouped=()):
    """The n newest unarchived session records of the account in that org that are in NO group (`grouped`: the 'code:local_<sid>' keys that already are): ['code:local_<sid>']."""
    recs = [r for r in _session_records(app_dir, acct, org) if 'code:' + r[1] not in grouped]
    if len(recs) < n:
        raise SystemExit('probe: the seat has fewer than %d unarchived, ungrouped sessions in %s' % (n, org))
    return ['code:' + sid for _, sid, _ in recs[:n]]


def ls_get(entries, name):
    e = entries.get(L.ls_key(name))
    return None if e is None else e[1]


def tree_sha(d):
    h = hashlib.sha256()
    for root, _, files in sorted(os.walk(d)):
        for f in sorted(files):
            if f == 'LOCK':
                continue
            p = os.path.join(root, f)
            h.update(os.path.relpath(p, d).encode() + b'\0' + open(p, 'rb').read())
    return h.hexdigest()


def pick_session(app_dir, acct, org, grouped=()):
    """The newest unarchived session record of the seat's account in that org that is in NO group (`grouped`: the 'code:local_<sid>' keys that already are): (sessionId, title).
    The probe puts it in its own group and a removal ungroups it, so a session that was grouped would lose its membership."""
    recs = [r for r in _session_records(app_dir, acct, org) if 'code:' + r[1] not in grouped]
    if not recs:
        raise SystemExit('probe: seat has no unarchived, ungrouped session record in %s/%s (every unarchived session is already in a group); nothing prepared' % (acct, org))
    return recs[0][1:]


def probe_puts(entries, scope, gid, member):
    """-> [(key, value)]: dframe-store with the probe group added to `scope`, and the pending marker. Every other field is kept as it is."""
    old = ls_get(entries, STORE)
    if old is None:
        raise SystemExit('probe: the seat has no %s' % STORE)
    j = json.loads(L.ls_decode(old))
    st = j['state']
    cg = st.setdefault('customGroupsByScope', {})
    sc = cg.get(scope) or {'groups': [], 'assignments': {}, 'order': {}}
    if any(g.get('name', '').casefold() == GROUP_NAME.casefold() for g in sc.get('groups', [])):
        raise SystemExit('probe: the seat already has a group named %r' % GROUP_NAME)
    sc = {**sc, 'groups': list(sc.get('groups', [])) + [{'id': gid, 'name': GROUP_NAME, 'mode': 'code'}],
          'assignments': {**sc.get('assignments', {}), member: gid}, 'order': {**sc.get('order', {}), gid: [member]}}
    cg[scope] = sc
    text = json.dumps(j, separators=(',', ':'), ensure_ascii=False)
    return [(L.ls_key(STORE), encode_like(old, text)), (L.ls_key(MARKER), L.ls_encode(scope + '|migrate'))]


def remove_puts(entries, scope, gid):
    """-> [(key, value)]: dframe-store without group `gid` in `scope` (group, assignments, order, manual section) and the plain pending marker."""
    old = ls_get(entries, STORE)
    if old is None:
        raise SystemExit('probe: the seat has no %s' % STORE)
    j = json.loads(L.ls_decode(old))
    st = j['state']
    sc = (st.get('customGroupsByScope') or {}).get(scope)
    if not sc or not any(g.get('id') == gid for g in sc.get('groups', [])):
        raise SystemExit('probe: the seat\'s stash does not hold the probe group %s' % gid)
    st['customGroupsByScope'][scope] = {**sc, 'groups': [g for g in sc['groups'] if g.get('id') != gid],
                                        'assignments': {k: v for k, v in sc.get('assignments', {}).items() if v != gid},
                                        'order': {k: v for k, v in sc.get('order', {}).items() if k != gid}}
    cs = (st.get('codeSidebarByScope') or {}).get(scope)
    if cs and isinstance(cs.get('sections'), list):
        st['codeSidebarByScope'][scope] = {**cs, 'sections': [x for x in cs['sections'] if x.get('id') != gid]}
    text = json.dumps(j, separators=(',', ':'), ensure_ascii=False)
    return [(L.ls_key(STORE), encode_like(old, text)), (L.ls_key(MARKER), L.ls_encode(scope))]


def read_state(ls_dir, scope):
    snap = L.read_snapshot(ls_dir)
    if snap.damaged_mid:
        raise SystemExit('probe: Local Storage is damaged mid-log; try again')
    out = {'clean': snap.clean}
    v = ls_get(snap.entries, STORE)
    st = json.loads(L.ls_decode(v))['state'] if v else {}
    out['groups'] = (st.get('customGroupsByScope') or {}).get(scope)
    m = ls_get(snap.entries, MARKER)
    out['marker'] = (L.ls_decode(m) or None) if m else None
    b = ls_get(snap.entries, BASE_KEY)
    out['base'] = (L.ls_decode(b) or None) if b else None
    p = ls_get(snap.entries, PIN_KEY)
    out['pins'] = sorted(json.loads(L.ls_decode(p))['value']) if p else None
    return out


def live_is(app_dir, acct):
    return S.same_uuid(S.live_account(app_dir), acct)


def locks(seats):
    return (S.Lock(os.path.join(seats, '.seat-write.lock'), wait=20, why='a seat switch, capture or keep-alive holds the seat lock; try again'),
            S.Lock(os.path.join(seats, S.SYNC_LOCK), wait=20))


def stage_and_swap(a, seat_ls, puts, check, record, pf):
    """Copy the seat's Local Storage, append `puts` to the copy, verify it with `check(state)`, back up the original, record, then swap. -> backup path."""
    stamp = time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:6]   # two probes in one second must not share a backup dir
    work = os.path.join(a.seats, 'probe-' + stamp)     # not mkdtemp: its owner-only ACL would move into the seat with the folder and lock the user out of admin-written files
    os.mkdir(work)
    try:
        staged = os.path.join(work, 'Local Storage')
        shutil.copytree(seat_ls, staged, ignore=shutil.ignore_patterns('LOCK'))
        L.append_batch(os.path.join(staged, 'leveldb'), puts)
        got = read_state(os.path.join(staged, 'leveldb'), record['scope'])
        if not got['clean'] or not check(got):
            raise SystemExit('probe: the staged copy does not read back as written; nothing changed')
        bdir = os.path.join(a.seats, '.sidebar-sync-backups', 'probe-' + stamp)
        os.makedirs(bdir)
        backup = os.path.join(bdir, 'Local Storage')
        record = {**record, 'backup': backup, 'staged_sha': tree_sha(staged), 'at': stamp}
        try:
            with open(pf, encoding='utf-8') as f:
                prev = f.read()                       # the earlier probe's record (a re-stage replaces it); None for a first --prepare
        except OSError:
            prev = None

        def undo_record():
            """The swap did not happen: the record goes back to what it was before (an earlier probe's record is never lost), or goes when there was none."""
            if prev is None:
                os.unlink(pf)
            else:
                S.write_text(pf + '.tmp', prev)
                os.replace(pf + '.tmp', pf)
        S.write_text(pf + '.tmp', S.jdump(record))
        os.replace(pf + '.tmp', pf)                   # recorded BEFORE the swap: --restore can always find the backup
        try:
            os.rename(seat_ls, backup)
        except OSError:
            undo_record()
            raise
        try:
            os.rename(staged, seat_ls)
        except OSError:
            os.rename(backup, seat_ls)                # put the original back; the probe did not happen
            undo_record()
            raise
        return backup
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run_prepare(a):
    seats = S.list_seats(a.seats)
    if a.seat not in seats:
        raise SystemExit('probe: %s is not a seat with an owner-uuid.txt' % a.seat)
    acct, pf = seats[a.seat], os.path.join(a.seats, PROBE_FILE)
    if os.path.exists(pf):
        raise SystemExit('probe: %s exists (a probe was already prepared); --check it, or --restore' % pf)
    seat_ls = os.path.join(a.seats, a.seat, 'Local Storage')
    lk1, lk2 = locks(a.seats)
    with lk1, lk2:
        if os.path.exists(pf):            # again under the locks: another probe may have been prepared since the first look
            raise SystemExit('probe: %s exists (a probe was already prepared); --check it, or --restore' % pf)
        if live_is(a.app, acct):          # checked under the lock, right before the write: the live app must not be on this seat
            raise SystemExit('probe: the app is on seat %s; switch away first' % a.seat)
        before = read_state(os.path.join(seat_ls, 'leveldb'), None)
        if before['marker'] or before['base']:        # the app has not taken its own queued upload yet: replacing the marker with `|migrate` would swallow it
            raise SystemExit('probe: seat %s still has an upload the app has not taken (a pending marker or base is set); launch the app on it once, let it upload, then try again' % a.seat)
        snap = L.read_snapshot(os.path.join(seat_ls, 'leveldb'))
        v = ls_get(snap.entries, STORE)
        scope = json.loads(L.ls_decode(v))['state'].get('lastSidebarScopeKey') if v else None
        if not isinstance(scope, str) or not scope.startswith(acct + '/'):
            raise SystemExit('probe: the seat\'s last sidebar scope %r is not its own account\'s' % scope)
        grouped = set(((json.loads(L.ls_decode(v))['state'].get('customGroupsByScope') or {}).get(scope) or {}).get('assignments') or {})
        sid, title = pick_session(a.app, acct, scope.split('/', 1)[1], grouped)
        gid, member = 'cg-' + str(uuid.uuid4()), 'code:' + sid
        record = {'seat': a.seat, 'account': acct, 'scope': scope, 'group_id': gid, 'group_name': GROUP_NAME, 'member': member,
                  'member_title': title, 'pins_before': before['pins'], 'phase': 'add'}
        backup = stage_and_swap(a, seat_ls, probe_puts(snap.entries, scope, gid, member),
                                lambda got: got['marker'] == scope + '|migrate' and any(g['id'] == gid for g in (got['groups'] or {}).get('groups', [])),
                                record, pf)
    print('probe prepared on seat %s: group %r (%s) holding %r; marker set; backup %s' % (a.seat, GROUP_NAME, gid, title, backup))
    return 0


def run_remove(a):
    r = load_record(a)
    if r.get('phase', 'add') != 'add':
        raise SystemExit('probe: the record is already at phase %r' % r.get('phase'))
    pf, seat_ls = os.path.join(a.seats, PROBE_FILE), os.path.join(a.seats, r['seat'], 'Local Storage')
    lk1, lk2 = locks(a.seats)
    with lk1, lk2:
        if live_is(a.app, r['account']):
            raise SystemExit('probe: the app is on seat %s; switch away first' % r['seat'])
        if tree_sha(seat_ls) == r['staged_sha']:
            raise SystemExit('probe: seat %s was never launched with the first probe; --restore instead' % r['seat'])
        before = read_state(os.path.join(seat_ls, 'leveldb'), None)
        if before['marker'] or before['base']:        # as in --prepare: the app's own queued upload would be sent without its base
            raise SystemExit('probe: seat %s still has an upload the app has not taken (a pending marker or base is set); launch the app on it once, let it upload, then try again' % r['seat'])
        snap = L.read_snapshot(os.path.join(seat_ls, 'leveldb'))
        if snap.damaged_mid:
            raise SystemExit('probe: Local Storage is damaged mid-log; try again')
        gid = r['group_id']
        record = {**r, 'phase': 'remove', 'pins_before': before['pins'], 'first_backup': r['backup']}
        backup = stage_and_swap(a, seat_ls, remove_puts(snap.entries, r['scope'], gid),
                                lambda got: got['marker'] == r['scope'] and not any(g['id'] == gid for g in (got['groups'] or {}).get('groups', [])),
                                record, pf)
    print('removal probe prepared on seat %s: group %r removed locally; plain marker set; backup %s' % (r['seat'], GROUP_NAME, backup))
    return 0


def store_of(entries):
    old = ls_get(entries, STORE)
    if old is None:
        raise SystemExit('probe: the seat has no %s' % STORE)
    return old, json.loads(L.ls_decode(old))


def run_setup3(a):
    r = load_record(a)
    if r.get('phase') != 'remove':
        raise SystemExit('probe: --setup3 needs probe 2 staged (phase remove), not %r' % r.get('phase'))
    pf, seat_ls = os.path.join(a.seats, PROBE_FILE), os.path.join(a.seats, r['seat'], 'Local Storage')
    lk1, lk2 = locks(a.seats)
    with lk1, lk2:
        if live_is(a.app, r['account']):
            raise SystemExit('probe: the app is on seat %s; switch away first' % r['seat'])
        if tree_sha(seat_ls) != r['staged_sha']:
            raise SystemExit('probe: seat %s was launched since probe 2 was staged; --setup3 must ride on the unlaunched probe 2' % r['seat'])
        snap = L.read_snapshot(os.path.join(seat_ls, 'leveldb'))
        old, j = store_of(snap.entries)
        scope = r['scope']
        sc = j['state']['customGroupsByScope'][scope]
        if any(g.get('name', '').startswith(Z3) for g in sc.get('groups', [])):
            raise SystemExit('probe: the seat already has zz3 groups')
        s1, s2, s3 = pick_sessions(a.app, r['account'], scope.split('/', 1)[1], 3, set(sc.get('assignments') or {}))
        ids = {k: 'cg-' + str(uuid.uuid4()) for k in 'ABCD'}
        sc = {**sc, 'groups': list(sc.get('groups', [])) + [{'id': ids[k], 'name': Z3 + k, 'mode': 'code'} for k in 'ABCD'],
              'assignments': {**sc.get('assignments', {}), s1: ids['A'], s2: ids['A'], s3: ids['B']},
              'order': {**sc.get('order', {}), ids['A']: [s1, s2], ids['B']: [s3]}}
        j['state']['customGroupsByScope'][scope] = sc
        text = json.dumps(j, separators=(',', ':'), ensure_ascii=False)
        record = {**r, 'phase': 'setup3', 'z3': {'ids': ids, 's': [s1, s2, s3], 'old_state': j['state']}}
        backup = stage_and_swap(a, seat_ls, [(L.ls_key(STORE), encode_like(old, text))],
                                lambda got: got['marker'] == scope and sum(g['name'].startswith(Z3) for g in (got['groups'] or {}).get('groups', [])) == 4,
                                record, pf)
    print('probe 3 set up on seat %s: zz3 A-D added beside probe 2 (plain marker kept); backup %s' % (r['seat'], backup))
    return 0


def run_stage3(a):
    r = load_record(a)
    if r.get('phase') != 'setup3':
        raise SystemExit('probe: --stage3 needs phase setup3, not %r' % r.get('phase'))
    pf, seat_ls = os.path.join(a.seats, PROBE_FILE), os.path.join(a.seats, r['seat'], 'Local Storage')
    lk1, lk2 = locks(a.seats)
    with lk1, lk2:
        if live_is(a.app, r['account']):
            raise SystemExit('probe: the app is on seat %s; switch away first' % r['seat'])
        if tree_sha(seat_ls) == r['staged_sha']:
            raise SystemExit('probe: seat %s was not launched since --setup3' % r['seat'])
        snap = L.read_snapshot(os.path.join(seat_ls, 'leveldb'))
        if snap.damaged_mid:
            raise SystemExit('probe: Local Storage is damaged mid-log; try again')
        before = read_state(os.path.join(seat_ls, 'leveldb'), None)
        if before['marker'] or before['base']:        # as in --prepare: the base alone also means an upload the app has not finished
            raise SystemExit('probe: the seat still has a pending upload; launch it online once more first')
        old, cur = store_of(snap.entries)
        scope, z = r['scope'], r['z3']
        ids, (s1, s2, s3) = z['ids'], z['s']
        base_state = z['old_state']
        sc = copy.deepcopy(base_state['customGroupsByScope'][scope])
        tid = 'cg-' + str(uuid.uuid4())
        sc['groups'] = [({**g, 'name': Z3 + 'A2'} if g['id'] == ids['A'] else g) for g in sc['groups'] if g['id'] != ids['D']] + [{'id': tid, 'name': Z3 + 'T', 'mode': 'code'}]
        sc['assignments'] = {**{k: v for k, v in sc['assignments'].items() if v != ids['D']}, s2: tid}
        sc['order'] = {**{k: [m for m in v if m != s2] for k, v in sc.get('order', {}).items() if k != ids['D']}, tid: [s2]}
        st = cur['state']
        st['customGroupsByScope'][scope] = sc
        cs = (st.get('codeSidebarByScope') or {}).get(scope)
        if cs and isinstance(cs.get('sections'), list):
            st['codeSidebarByScope'][scope] = {**cs, 'sections': [x for x in cs['sections'] if x.get('id') != ids['D']]}
        text = json.dumps(cur, separators=(',', ':'), ensure_ascii=False)
        base = json.dumps({'stamp': scope, 'replaced': [], 'base': wire_base(base_state, scope)}, separators=(',', ':'), ensure_ascii=False)
        if S.wire_length(base) > 100000:
            raise SystemExit('probe: the base is over the app\'s 100,000-character limit')
        record = {**r, 'phase': 'stage3', 'z3': {**z, 'T': tid}, 'pins_before': before['pins']}
        backup = stage_and_swap(a, seat_ls, [(L.ls_key(STORE), encode_like(old, text)), (L.ls_key(MARKER), L.ls_encode(scope)), (L.ls_key(BASE_KEY), L.ls_encode(base))],
                                lambda got: got['marker'] == scope and any(g['id'] == tid for g in (got['groups'] or {}).get('groups', [])), record, pf)
    print('probe 3 staged on seat %s: OLD + (T, A->A2, -D), plain marker and three-way base; backup %s' % (r['seat'], backup))
    return 0


def load_record(a):
    try:
        return S.jread(os.path.join(a.seats, PROBE_FILE))
    except (OSError, ValueError):
        raise SystemExit('probe: no probe record (%s)' % PROBE_FILE)


def run_check(a):
    r = load_record(a)
    tmp = tempfile.mkdtemp(prefix='probe-check-')
    try:
        # ONE hold of the seat lock covers choosing the source, copying it and reading it: the app cannot be switched to or from the probe seat between the choice and the copy.
        # snapshot_live itself (not the _locked helper, which takes the same lock again and would wait on itself).
        with S.Lock(os.path.join(a.seats, '.seat-write.lock'), wait=S.RECOPY_WAIT, why='a seat switch, capture or keep-alive holds the seat lock; try again'):
            if live_is(a.app, r['account']):
                where = 'live'
                ls_dir, _ = S.snapshot_live(a.app, tmp)
            else:
                where = 'stash'
                ls_dir = os.path.join(a.seats, r['seat'], 'Local Storage', 'leveldb')
            got = read_state(ls_dir, r['scope'])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    groups = (got['groups'] or {}).get('groups', [])
    g = next((x for x in groups if x.get('id') == r['group_id']), None)
    by_name = [x for x in groups if x.get('name', '').casefold() == GROUP_NAME.casefold()]
    member_ok = (got['groups'] or {}).get('assignments', {}).get(r['member']) == r['group_id']
    pins_b, pins_n = set(r['pins_before'] or []), set(got['pins'] or [])
    z3 = None
    if 'z3' in r:
        asg = (got['groups'] or {}).get('assignments', {})
        name = {x['id']: x.get('name') for x in groups}
        z3 = {'groups': sorted(x.get('name') for x in groups if x.get('name', '').startswith(Z3)),
              'members': {m: name.get(asg.get(m)) for m in r['z3']['s']}, 'base_key_present': got.get('base') is not None}
    print(json.dumps({'phase': r.get('phase', 'add'), 'read_from': where, 'group_present': g is not None, 'same_name_groups': len(by_name), 'member_assigned': member_ok,
                      'marker': got['marker'], 'groups_total': len(groups), 'pins_lost': sorted(pins_b - pins_n),
                      'pins_added': sorted(pins_n - pins_b), 'snapshot_clean': got['clean'], 'zz3': z3}, indent=1, ensure_ascii=False))
    return 0


def undone_text(r):
    if r.get('phase', 'add') == 'add':
        return 'its Local Storage is the original again'
    if r['phase'] == 'setup3':
        return 'its Local Storage is as probe 2 (--remove) staged it: that removal is still queued and is sent at the next launch of the seat, and this record of it is gone'
    return 'its Local Storage is as it was before the %s step; the groups the earlier probe steps made are still there: delete them in the app' % r['phase']


def run_restore(a):
    r = load_record(a)
    seat_ls = os.path.join(a.seats, r['seat'], 'Local Storage')
    lk1, lk2 = locks(a.seats)
    with lk1, lk2:
        if live_is(a.app, r['account']):
            raise SystemExit('probe: the app is on seat %s; restore only applies before the seat was launched' % r['seat'])
        if not os.path.exists(seat_ls) and os.path.isdir(r['backup']):
            # the probe was interrupted between its two renames: the original is only in the backup, and the staged copy never went in
            os.rename(r['backup'], seat_ls)
            shutil.rmtree(os.path.join(a.seats, 'probe-' + r['at']), ignore_errors=True)
            os.unlink(os.path.join(a.seats, PROBE_FILE))
            print('probe undone on seat %s: it was interrupted during the swap; %s' % (r['seat'], undone_text(r)))
            return 0
        if tree_sha(seat_ls) != r['staged_sha']:
            raise SystemExit('probe: the seat\'s Local Storage changed since the probe (it was launched); delete the probe group in the app instead')
        aside = seat_ls + '.probe-undone'
        os.rename(seat_ls, aside)
        try:
            os.rename(r['backup'], seat_ls)
        except OSError:
            os.rename(aside, seat_ls)                 # the seat is never left without a Local Storage: the probe's copy goes back, and the record stays for a retry
            raise
        shutil.rmtree(aside, ignore_errors=True)
        os.unlink(os.path.join(a.seats, PROBE_FILE))
    print('probe undone on seat %s: %s' % (r['seat'], undone_text(r)))
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog='sidebar-group-probe.py')
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument('--prepare', action='store_true')
    g.add_argument('--check', action='store_true')
    g.add_argument('--remove', action='store_true')
    g.add_argument('--setup3', action='store_true')
    g.add_argument('--stage3', action='store_true')
    g.add_argument('--restore', action='store_true')
    p.add_argument('--seat', default='')
    p.add_argument('--root')
    a = p.parse_args(argv)
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    a.seats = os.path.join(a.root, 'seats') if a.root else os.path.join(os.path.expanduser('~'), '.claude-app-seats')
    a.app = os.path.join(a.root, 'app') if a.root else os.path.join(os.environ.get('APPDATA', ''), 'Claude')
    if a.prepare and not a.seat:
        p.error('--prepare needs --seat')
    try:
        return run_prepare(a) if a.prepare else run_check(a) if a.check else run_remove(a) if a.remove else run_setup3(a) if a.setup3 else run_stage3(a) if a.stage3 else run_restore(a)
    except (S.Skip, L.LdbError) as e:
        print('probe refused: %s' % e)
        return 1


if __name__ == '__main__':
    sys.exit(main())
