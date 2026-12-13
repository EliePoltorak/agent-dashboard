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
  --restore            only before the seat was ever launched (its stash still holds the copy this probe made): puts the backup back.

Stdlib only. Run as `py -3 -I sidebar-group-probe.py ...`. `--root <dir>` = sandbox (seats in <dir>\\seats, app in <dir>\\app).
"""
import argparse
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


def ls_get(entries, name):
    e = entries.get(L.ls_key(name))
    return None if e is None else e[1]


def encode_like(old, text):
    """The new value in the same one-byte prefix form as the old one (\\x00 UTF-16LE or \\x01 Latin-1), Latin-1 only when it fits."""
    if old and old[0] == 0:
        return b'\x00' + text.encode('utf-16-le')
    return L.ls_encode(text)


def tree_sha(d):
    h = hashlib.sha256()
    for root, _, files in sorted(os.walk(d)):
        for f in sorted(files):
            if f == 'LOCK':
                continue
            p = os.path.join(root, f)
            h.update(os.path.relpath(p, d).encode() + b'\0' + open(p, 'rb').read())
    return h.hexdigest()


def pick_session(app_dir, acct, org):
    """The newest unarchived session record of the seat's account in that org: (sessionId, title)."""
    best = None
    for p in glob.glob(os.path.join(app_dir, 'claude-code-sessions', acct, org, 'local_*.json')):
        try:
            j = S.jread(p)
        except (OSError, ValueError):
            continue
        sid = j.get('sessionId')
        if not isinstance(sid, str) or not sid.startswith('local_') or j.get('isArchived'):
            continue
        last = j.get('lastActivityAt') if isinstance(j.get('lastActivityAt'), (int, float)) else 0
        if best is None or last > best[0]:
            best = (last, sid, str(j.get('title') or sid))
    if best is None:
        raise SystemExit('probe: seat has no unarchived session record in %s/%s' % (acct, org))
    return best[1], best[2]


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
    out['marker'] = L.ls_decode(m) if m else None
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
    work = tempfile.mkdtemp(prefix='probe-', dir=a.seats)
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
        S.write_text(pf + '.tmp', S.jdump(record))
        os.replace(pf + '.tmp', pf)                   # recorded BEFORE the swap: --restore can always find the backup
        try:
            os.rename(seat_ls, backup)
        except OSError:
            os.unlink(pf)
            raise
        try:
            os.rename(staged, seat_ls)
        except OSError:
            os.rename(backup, seat_ls)                # put the original back; the probe did not happen
            os.unlink(pf)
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
        if live_is(a.app, acct):          # checked under the lock, right before the write: the live app must not be on this seat
            raise SystemExit('probe: the app is on seat %s; switch away first' % a.seat)
        before = read_state(os.path.join(seat_ls, 'leveldb'), None)
        snap = L.read_snapshot(os.path.join(seat_ls, 'leveldb'))
        v = ls_get(snap.entries, STORE)
        scope = json.loads(L.ls_decode(v))['state'].get('lastSidebarScopeKey') if v else None
        if not isinstance(scope, str) or not scope.startswith(acct + '/'):
            raise SystemExit('probe: the seat\'s last sidebar scope %r is not its own account\'s' % scope)
        sid, title = pick_session(a.app, acct, scope.split('/', 1)[1])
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
        snap = L.read_snapshot(os.path.join(seat_ls, 'leveldb'))
        if snap.damaged_mid:
            raise SystemExit('probe: Local Storage is damaged mid-log; try again')
        gid = r['group_id']
        record = {**r, 'phase': 'remove', 'pins_before': read_state(os.path.join(seat_ls, 'leveldb'), None)['pins'], 'first_backup': r['backup']}
        backup = stage_and_swap(a, seat_ls, remove_puts(snap.entries, r['scope'], gid),
                                lambda got: got['marker'] == r['scope'] and not any(g['id'] == gid for g in (got['groups'] or {}).get('groups', [])),
                                record, pf)
    print('removal probe prepared on seat %s: group %r removed locally; plain marker set; backup %s' % (r['seat'], GROUP_NAME, backup))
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
        if live_is(a.app, r['account']):
            where = 'live'
            ls_dir, _ = S.snapshot_live_locked(a.seats, a.app, tmp)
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
    print(json.dumps({'phase': r.get('phase', 'add'), 'read_from': where, 'group_present': g is not None, 'same_name_groups': len(by_name), 'member_assigned': member_ok,
                      'marker': got['marker'], 'groups_total': len(groups), 'pins_lost': sorted(pins_b - pins_n),
                      'pins_added': sorted(pins_n - pins_b), 'snapshot_clean': got['clean']}, indent=1))
    return 0


def run_restore(a):
    r = load_record(a)
    seat_ls = os.path.join(a.seats, r['seat'], 'Local Storage')
    lk1, lk2 = locks(a.seats)
    with lk1, lk2:
        if live_is(a.app, r['account']):
            raise SystemExit('probe: the app is on seat %s; restore only applies before the seat was launched' % r['seat'])
        if tree_sha(seat_ls) != r['staged_sha']:
            raise SystemExit('probe: the seat\'s Local Storage changed since the probe (it was launched); delete the probe group in the app instead')
        aside = seat_ls + '.probe-undone'
        os.rename(seat_ls, aside)
        os.rename(r['backup'], seat_ls)
        shutil.rmtree(aside, ignore_errors=True)
        os.unlink(os.path.join(a.seats, PROBE_FILE))
    print('probe undone on seat %s: its Local Storage is the original again' % r['seat'])
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog='sidebar-group-probe.py')
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument('--prepare', action='store_true')
    g.add_argument('--check', action='store_true')
    g.add_argument('--remove', action='store_true')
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
        return run_prepare(a) if a.prepare else run_check(a) if a.check else run_remove(a) if a.remove else run_restore(a)
    except (S.Skip, L.LdbError) as e:
        print('probe refused: %s' % e)
        return 1


if __name__ == '__main__':
    sys.exit(main())
